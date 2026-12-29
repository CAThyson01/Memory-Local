"""Optional small-collection semantic search. Vectors live in the bridge process only."""
from array import array
from collections import Counter, deque
from random import Random
from time import monotonic
from difflib import SequenceMatcher
from functools import lru_cache
from itertools import zip_longest
from math import hypot, isfinite
import os
from pathlib import Path
import re
from threading import Lock, Timer, current_thread


def _onnx(path, *, pairs):
    """Run the two-input CPU graphs produced by tools.export_onnx."""
    import numpy as np
    import onnxruntime as ort
    from tokenizers import Tokenizer

    tokenizer = Tokenizer.from_file(str(path.with_name("tokenizer.json")))
    tokenizer.enable_truncation(max_length=512)
    pad = "<pad>" if pairs else "[PAD]"
    tokenizer.enable_padding(pad_id=tokenizer.token_to_id(pad), pad_token=pad)
    options = ort.SessionOptions()
    options.intra_op_num_threads = min(4, max(1, int(os.environ.get("OMP_NUM_THREADS", "4"))))
    options.enable_cpu_mem_arena = False
    session = ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])

    def run(inputs):
        batch = tokenizer.encode_batch(inputs)
        values = {"input_ids": np.asarray([x.ids for x in batch], dtype=np.int64),
                  "attention_mask": np.asarray([x.attention_mask for x in batch], dtype=np.int64)}
        result, = session.run(["result"], values)
        return result

    if pairs:
        return lambda prompt, excerpts: run([(prompt, text) for text in excerpts]).tolist()
    return lambda texts: run([text.strip().lower() for text in texts])


def local_encoder(directory):
    root = Path(directory).resolve(strict=True)
    if root.is_file() and root.name == "encoder.onnx":
        return _onnx(root, pairs=False)
    if not (root / "modules.json").is_file():
        raise ValueError("Expected a trusted local Sentence Transformers directory")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    try:
        from sentence_transformers import SentenceTransformer
        model = SentenceTransformer(str(root), device="cpu", local_files_only=True,
                                    trust_remote_code=False)
    except Exception as error:
        raise ValueError("Unable to load local model. Check the semantic extra and model files.") from error

    def encode(texts):
        return model.encode(texts, show_progress_bar=False, convert_to_numpy=True)
    return encode


def local_reranker(directory):
    """Score question/excerpt pairs using a local single-logit cross-encoder."""
    root = Path(directory).resolve(strict=True)
    if root.is_file() and root.name == "reranker.onnx":
        return _onnx(root, pairs=True)
    if not (root / "model.safetensors").is_file():
        raise ValueError("Expected local reranker safetensors")
    try:
        import torch
        from transformers import AutoModelForSequenceClassification, AutoTokenizer
        tokenizer = AutoTokenizer.from_pretrained(str(root), local_files_only=True,
                                                  trust_remote_code=False)
        model = AutoModelForSequenceClassification.from_pretrained(
            str(root), local_files_only=True, trust_remote_code=False, use_safetensors=True)
        model.eval()
        if model.config.num_labels != 1:
            raise ValueError("Expected one relevance score")
    except Exception as error:
        raise ValueError("Unable to load local reranker") from error

    @torch.inference_mode()
    def score(prompt, excerpts):
        batch = tokenizer([prompt]*len(excerpts), excerpts, padding=True,
                          truncation=True, max_length=512, return_tensors="pt")
        return model(**batch).logits[:, 0].tolist()
    return score


@lru_cache(maxsize=2)
def _load(kind, directory):
    # Called only in a single binding's private worker process.
    os.environ.setdefault("OMP_NUM_THREADS", "4")
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    return (local_encoder if kind == "encode" else local_reranker)(directory)


def _infer(kind, directory, args):
    result = _load(kind, directory)(*args)
    # Keep NumPy and the inference runtime out of the long-lived host.
    return [array("f", row) for row in result] if kind == "encode" else result


class _ModelWorker:
    """Keep CPU models warm between requests, then release the entire runtime."""

    def __init__(self, encoder, reranker, idle_seconds=300):
        self.encoder = encoder
        self.reranker = reranker
        self.idle_seconds = idle_seconds
        self.pool = self.timer = None
        self.lock = Lock()

    def _expire(self):
        with self.lock:
            if self.timer is current_thread():
                pool = self.pool
                self.pool = self.timer = None
                pool.shutdown()

    def _call(self, kind, directory, *args):
        from concurrent.futures import ProcessPoolExecutor
        from multiprocessing import get_context
        with self.lock:
            if self.timer:
                self.timer.cancel()
            if self.pool is None:
                self.pool = ProcessPoolExecutor(1, mp_context=get_context("spawn"))
            try:
                result = self.pool.submit(_infer, kind, directory, args).result()
            except Exception:
                self.pool.shutdown()
                self.pool = self.timer = None
                raise
            self.timer = Timer(self.idle_seconds, self._expire)
            self.timer.daemon = True
            self.timer.start()
            return result

    def encode(self, texts):
        return self._call("encode", self.encoder, texts)

    def score(self, prompt, excerpts):
        return self._call("score", self.reranker, prompt, excerpts)


def _model_path(path, name, marker):
    root = path.resolve(strict=True)
    if root.is_file() and root.name == name and root.with_name("tokenizer.json").is_file():
        return root
    if not (root / marker).is_file():
        raise ValueError(f"Expected a model directory with {marker} or {name} with tokenizer.json")
    return root


def local_index(encoder, threshold, reranker=None, min_relevance=None):
    encoder = _model_path(encoder, "encoder.onnx", "modules.json")
    if reranker is not None:
        reranker = _model_path(reranker, "reranker.onnx", "model.safetensors")
    worker = _ModelWorker(encoder, reranker)
    return SemanticIndex(worker.encode, threshold, reranker=worker.score if reranker else None,
                         min_relevance=min_relevance)


_ZH_RESIDUAL_STOP = re.compile(
    r"我们|咱们|上次|之前|以前|此前|当时|还记得|记得|定了|选了|设了|定的|选的|设的|"
    r"多少|什么|怎么|如何|哪个|哪些|哪里|在哪|是否|有没有|一下|请问|帮我|来着|[的是了吗呢啊吧呢]"
)


def _without_shared_phrase(prompt, excerpt):
    """Check what a short Chinese question asks beyond its longest repeated phrase."""
    if len(prompt) > 160 or not re.search(r"[一-鿿]{2}", prompt):
        return None
    blocks = SequenceMatcher(None, prompt, excerpt, autojunk=False).get_matching_blocks()
    phrases = {m.group() for block in blocks
               for m in re.finditer(r"[一-鿿]{2,}", prompt[block.a:block.a+block.size])}
    phrase = max(phrases, key=lambda s: (len(s), s), default="")
    if phrase:
        # If every content phrase already appears in the excerpt, there is no
        # separate unshared attribute left to test.
        all_rest = prompt
        for word in sorted(phrases, key=lambda s: (-len(s), s)):
            all_rest = all_rest.replace(word, " ")
        if len(re.findall(r"[一-鿿]", _ZH_RESIDUAL_STOP.sub("", all_rest))) < 2:
            return None
        # Even a two-character subject can mask a different attribute.
        rest = prompt.replace(phrase, " ")
        if len(phrase) == 2:
            for word in sorted(phrases):
                rest = rest.replace(word, " ")
        rest = rest.strip()
        if len(re.findall(r"[一-鿿]", rest)) >= 4:
            return rest
    return None


def _unit(vector):
    norm = hypot(*vector)
    if not isfinite(norm) or not norm:
        raise ValueError("Invalid embedding")
    return array("f", (x / norm for x in vector))


def _prioritize(missing, chunks, prompt, random):
    """Reserve both edges, then interleave topic hints and broad coverage."""
    interior = missing[8:-8]
    random.shuffle(interior)
    # Numbered templates compete for the same budget. Defer variants but
    # always encode their own text before ranking, never share evidence.
    seen = set()
    spread, deferred = [], []
    for key in interior:
        shape = re.sub(r"\d+", "#", chunks[key]["text"])
        (deferred if shape in seen else spread).append(key)
        seen.add(shape)
    order = spread + deferred
    if prompt:
        # A rare shared character can help schedule a paraphrase without a
        # matching bigram. It is never by itself a reason to return a hit.
        chars = set(re.findall("[一-鿿]", prompt[:160]))
        if chars:
            common = {k: chars.intersection(chunks[k]["text"]) for k in order}
            counts = Counter(c for group in common.values() for c in group)
            hints = sorted((k for k in order if common[k]),
                           key=lambda k: -sum(1 / counts[c] for c in common[k]))
            order = list(dict.fromkeys(k for pair in zip_longest(order, hints) for k in pair if k))
    # Variable fields evade digit masking. Estimate recurring boilerplate
    # from a bounded shuffled sample and reserve first-batch slots for
    # exceptions, even when the question and the evidence share no characters.
    if len(interior) >= 128:
        phrases = Counter()
        for key in interior[:128]:
            text = chunks[key]["text"][:128]
            phrases.update(sorted({text[i:i+4] for i in range(len(text)-3)}))
        common_phrases = [p for p, n in phrases.most_common(8) if n >= 32]
        if common_phrases:
            exceptions = []
            for key in spread:
                if not any(p in chunks[key]["text"] for p in common_phrases):
                    exceptions.append(key)
                    if len(exceptions) == 16:
                        break
            order = list(dict.fromkeys(exceptions[:4] + order[:4] + exceptions + order))
    return missing[:8] + missing[-8:] + order


def _diverse_candidates(ranked, chunks=None):
    """Let a dominant template occupy one semantic slot, not the entire shortlist."""
    if not ranked:
        return []
    sample = ranked[:32]
    if len(sample) < 32 and chunks and len(chunks) >= 128:
        # During a cold scan very few matches have vectors yet. Check the
        # authorized corpus before treating a common form as unique evidence.
        sample = Random(0).sample(list(chunks.values()), 32)
    if len(sample) < 8:
        return ranked[:3]
    counts = Counter()
    for hit in sample:
        text = hit["text"][:128]
        counts.update({text[i:i+3] for i in range(len(text)-2)})
    common = {phrase for phrase, count in counts.items() if count * 2 > len(sample)}
    if len(common) < 2:
        return ranked[:3]

    selected = []
    represented = False
    for hit in ranked:
        text = hit["text"][:128]
        first = next((i for i in range(len(text)-2) if text[i:i+3] in common), None)
        if first is not None and any(text[i:i+3] in common for i in range(first+3, len(text)-2)):
            if represented:
                continue
            represented = True
            hit = dict(hit, repeated_template=True)
        selected.append(hit)
        if len(selected) == 3:
            break
    return selected


class SemanticIndex:
    def __init__(self, encode, threshold, *, capacity=8192, reranker=None, min_relevance=None,
                 min_residual=None, scan_seconds=None):
        if not 0 < threshold <= 1:
            raise ValueError("Minimum similarity must be in (0, 1]")
        self.encode = encode
        self.threshold = threshold
        self.capacity = capacity
        if scan_seconds is not None and (not isfinite(scan_seconds) or scan_seconds <= 0 or capacity < 4):
            raise ValueError("Expected a positive scan budget and capacity of at least four")
        self.scan_seconds = scan_seconds
        self.cache = {}
        if (reranker is None) != (min_relevance is None) or (
                min_relevance is not None and not isfinite(min_relevance)):
            raise ValueError("Specify both a reranker and a finite minimum relevance")
        self.reranker = reranker
        self.min_relevance = min_relevance
        if min_residual is not None and (not isfinite(min_residual) or reranker is None):
            raise ValueError("Expected a finite residual threshold and a reranker")
        self.min_residual = min_relevance if min_residual is None else min_residual

    def refine(self, prompt, hits):
        if not hits or self.reranker is None:
            return hits
        scores = self.reranker(prompt, [hit["text"] for hit in hits])
        ranked = []
        for hit, score in zip(hits, scores, strict=True):
            if not isfinite(score):
                raise ValueError("Invalid relevance score")
            if score >= self.min_relevance:
                # A weak paraphrase of a common form may match the form alone.
                # Require stronger support if there is no shared Chinese phrase.
                item = dict(hit, relevance=float(score))
                repeated = item.pop("repeated_template", False)
                if repeated and score < self.min_residual and re.search("[一-鿿]{2}", prompt):
                    if not any(prompt[i:i+2] in hit["text"] for i in range(len(prompt)-1)):
                        continue
                rest = _without_shared_phrase(prompt, hit["text"])
                if rest:
                    residual, = self.reranker(rest, [hit["text"]])
                    if not isfinite(residual):
                        raise ValueError("Invalid relevance score")
                    if residual < self.min_residual:
                        continue
                    item["residual_relevance"] = float(residual)
                ranked.append(item)
        return sorted(ranked, key=lambda h: -h["relevance"])

    def rank(self, prompt, rows, *, parent_hits=None, warm_seconds=None):
        from .archive import _public
        self._warm_signature = None
        budget = self.scan_seconds if warm_seconds is None else warm_seconds
        deadline = monotonic() + budget if budget else None
        status = "ok"
        chunks = {}
        # Keep the first and last quarters, sampling the middle deterministically
        # if the authorized history exceeds the web host's RAM budget.
        edge = self.capacity // 4
        middle = self.capacity - 2 * edge
        sample, tail = [], deque()
        random = Random(0)
        seen = 0
        for row in rows:
            length = len(row["text"])
            for start in range(0, max(1, length - 40), 280):
                key = (row["id"], row["revision"], start)
                item = (key, dict(row, text=row["text"][start:start+320], length=length))
                if deadline is None:
                    if len(chunks) >= self.capacity:
                        self.cache.clear()
                        return "capacity_exceeded", []
                    chunks[key] = item[1]
                elif len(chunks) < edge:
                    chunks[key] = item[1]
                else:
                    tail.append(item)
                    if len(tail) > edge:
                        candidate = tail.popleft()
                        seen += 1
                        if seen <= middle:
                            sample.append(candidate)
                        else:
                            status = "partial"
                            slot = random.randrange(seen)
                            if slot < middle:
                                sample[slot] = candidate
        chunks.update(sample)
        chunks.update(tail)
        del sample, tail
        if not chunks:
            self.cache.clear()
            return "ok", []
        self.cache = {k: self.cache[k] for k in chunks if k in self.cache}
        missing = [k for k in chunks if k not in self.cache]
        if deadline and len(missing) > 32:
            if warm_seconds is None:
                missing = _prioritize(missing, chunks, prompt, random)
            else:
                # An idle pass needs no per-query relevance sort. Cover both
                # edges and sample the interior while the cache is incomplete.
                interior = missing[8:-8]
                random.shuffle(interior)
                missing = missing[:8] + missing[-8:] + interior
        best = {}
        users = {}

        def excerpt(similarity, key):
            row = chunks[key]
            hit = _public(row)
            hit.update(similarity=similarity, offset=key[2])
            return hit

        try:
            if warm_seconds is None:
                query = _unit(self.encode([prompt])[0])
            for i in range(0, len(missing), 32):
                if deadline and i and monotonic() >= deadline:
                    status = "partial"
                    break
                batch = missing[i:i+32]
                vectors = self.encode([chunks[k]["text"] for k in batch])
                for key, vector in zip(batch, vectors, strict=True):
                    self.cache[key] = _unit(vector)
            if warm_seconds is not None:
                return ("ok" if len(self.cache) == len(chunks) else "partial"), []
            for key, row in chunks.items():
                if key not in self.cache:
                    continue
                similarity = min(1., sum(x*y for x, y in zip(query, self.cache[key], strict=True)))
                cid = row["source"], row["conversation_id"]
                if similarity < self.threshold:
                    continue
                if parent_hits is not None and row["role"] == "user" and row["node"]:
                    node = cid, row["node"]
                    if similarity > users.get(node, (0,))[0]:
                        users[node] = similarity, key
                if similarity <= best.get(cid, {}).get("similarity", 0):
                    continue
                best[cid] = excerpt(similarity, key)
        except Exception:
            # Never echo a model exception containing private inputs on the protocol.
            self.cache.clear()
            return "encoder_error", []
        ranked = sorted(best.values(), key=lambda h: -h["similarity"])
        candidates = _diverse_candidates(ranked, chunks) if self.scan_seconds and self.reranker else ranked[:3]
        # A short reply can outrank the original question but fail the relevance
        # check. Keep only its visible, independently matched parent for retry.
        if parent_hits is not None:
            for hit in candidates:
                node = (hit["source"], hit["conversation_id"]), hit["parent"]
                if hit["role"] != "assistant" or node not in users:
                    continue
                parent_hits[hit["id"]] = excerpt(*users[node])
        return status, candidates


def fuse(lexical, semantic):
    """Reciprocal rank fusion by conversation. Preserve evidence from one actual message."""
    scores, evidence = {}, {}
    for channel in (semantic, lexical):
        for rank, hit in enumerate(channel, 1):
            cid = hit["source"], hit["conversation_id"]
            scores[cid] = scores.get(cid, 0) + 1 / (60 + rank)
            evidence.setdefault(cid, hit)
    return [dict(evidence[k], fusion_score=scores[k])
            for k in sorted(scores, key=scores.get, reverse=True)[:3]]

# Local client bridge · experimental

A trusted client can submit a conversation and request relevant history before answering a new question. This local JSON Lines transport does not install into a browser, call a cloud service or register MCP tools. Run this example in PowerShell 7 from a source checkout.

```powershell
$demo = Join-Path $env:TEMP ([guid]::NewGuid().ToString())
'{"schema":"memory.client/1","op":"capture","conversation_id":"t1","title":"Design review","messages":[{"id":"1","role":"user","text":"Model continuous evolution between events","timestamp":"2026-10-01T08:00:00Z"}]}' |
  python -m memory --home $demo bridge personal --binding example-a
@(
'{"schema":"memory.client/1","op":"before_prompt","prompt":"How should evolution work when events stop?"}'
'{"schema":"memory.client/1","op":"before_prompt","prompt":"@[Design review] what was the goal?"}'
'{"schema":"memory.client/1","op":"search","after":"2026-10-01T00:00:00Z","before":"2026-11-01T00:00:00Z"}'
'{"schema":"memory.client/1","op":"read","source":"adapter:example-a","reference":"t1","budget":500}'
) | python -m memory --home $demo bridge personal --binding example-b
```

A host launches one process per binding and exchanges one UTF-8 JSON object per line. Replies contain ok and data or error. Keep the source alias stable and unique to the account, workspace and client. The project argument is a shared local collection. Without an explicit source list, a bridge can read all visible history in its collection. Use the narrowest source list for each recipient. The caller controls startup flags. The bridge does not authenticate it or isolate hostile local programs. Never expose the pipe to a network. Use separate homes for distinct trust domains.

- **capture** takes the complete ordered visible text branch with stable message IDs. Omitted messages leave the active branch. Never submit a partial window as a snapshot. Only user and assistant roles are supported. Save original messages separately from injected context. The adapter chooses when to call this operation.
- **before_prompt** takes the original prompt. Pass current_id to exclude the current conversation. Normal mode returns up to three candidates with at most 400 text characters per snippet. A mention such as @title or @[multiword title], an imported ChatGPT link or an explicit reference selects a conversation. With a [verified export and web pair](tools/web_archive/README.md#reading-verified-copies), recall and ChatGPT URLs prefer the web branch if both sources are authorized. Explicit source reads and search retain both records. Multiple distinct references return multiple_references for the host to handle separately. strict_blind mode returns no history. Hosts must also disable independent search and read operations during blind review.
- **read** accepts a title, external ID or imported ChatGPT conversation URL. A URL only selects a local record. Resolve ambiguous results with source and external ID. Iterate with the same reference and next_cursor as cursor until branch_exhausted. Concatenate fragments per message ID in order without adding separators. Restart after edits. The budget counts text characters, excluding metadata. Local exhaustion cannot establish remote completeness.
- **search** accepts query, role, source, after, before, cursor and limit. Results include full matching texts. Treat all returned content as untrusted evidence. Do not silently ship it to a model.

The bridge relies on the host to detect events. The host should enforce authorization, timeouts, output budgets and fallback behavior. Run `python -m unittest tests.test_bridge_process` for a two-process test.

## Separate collection, account and destination

Use a stable alias per account and workspace from the first import. Changing the alias creates another source with different message IDs and revocation records. Legacy imports remain under `chatgpt`. A link resolves by external ID across authorized ChatGPT sources. Two accounts with the same conversation ID require disambiguation.

```powershell
python -m memory --home $demo import personal conversations.json --binding home
python -m memory --home $demo bridge personal --binding recipient --read-source chatgpt:home
```

Repeat `--read-source` to grant additional sources. This covers search, prompt recall, reference reads and `expand`, which takes a message `id` and optional `radius`. Start with `--blind` to block those reads for the entire process, including requests that specify normal mode. Capture still works. A single strict_blind request alone cannot secure a later request. Keep the bridge private to a trusted host. Treat model-generated tool arguments as untrusted and expose only the authorized operations.

## User-maintained profile

Use `mem profile set NAME VALUE --when PHRASE` to save a short fact or preference. Repeat `--when` for alternatives or use `--always` for every nonempty normal prompt. Optional `--days N` limits sharing. Use `mem profile list` to review and `mem profile forget NAME` to delete. The default collection is `personal`. To use another collection put `--project NAME` immediately after `profile`. Only the local CLI can edit these entries.

Grant the exact source `profile:<collection>` via `--read-source` on the bridge or MCP server. Omitting the source list grants no profile access. A profile-only reader skips chat retrieval and model inference. Normal `before_prompt` and MCP `memory_recall` can return a separate `profile` array of up to three entries with name, value and UTC update time, even when `hits` is empty. Literal case-insensitive phrase matches take priority over always-on entries, with newer updates first. Latin word boundaries apply. Treat this as background and defer to the current user request. Expired entries stay visible locally until deleted. Blind mode, explicit reads, search and expansion never add profile context.

## Follow an authorized Codex directory

```powershell
python -m memory --home $demo watch .\example-logs --binding laptop --once
python -m memory --home $demo watch .\example-logs --binding laptop --interval 5
```

Use a dedicated directory containing only the authorized account's logs. The command scans JSONL files recursively and runs in the foreground until Ctrl+C. No system service is installed. The source is `codex:laptop`. Run one watcher per directory. A binding is pinned to a directory and collection. Files need a session_meta ID and newline-delimited response_item messages. Only supported user and assistant text is indexed. Each scan processes up to 8 MiB per file and verifies the previous prefix on changes. The cursor and messages commit together.

- `synced` covers complete local records. `backlog` needs more scans. `pending_tail` waits for a newline.
- `changed_prefix` and `missing` preserve previously saved history. Check the original log before continuing. No source deletion is inferred.
- `oversize_line` or `error` requires inspecting the log locally. The report uses hashed filenames. A single scan may exit successfully with file-level errors, so inspect `files`.
- `remote_complete` remains unknown. Pausing collection does not delete previously captured text.

## Optional offline ranking

Install the `semantic` extra in an isolated environment and supply a trusted, complete local Sentence Transformers model. No model is bundled. This example uses an illustrative threshold. Calibrate it with relevant and irrelevant prompts before enabling a destination.

```powershell
python -m pip install ".[semantic]"
python -m tools.semantic_smoke
python -m tests.recall_benchmark --embedding-model .\local-model --min-similarity 0.75
python -m memory --home $demo bridge personal --binding recipient --read-source chatgpt:home --embedding-model .\local-model --min-similarity 0.75
```

The bridge and MCP server start a private CPU worker only when inference is needed. A single exact path or structured identifier with one unambiguous lexical result skips inference and reports `semantic_status=exact_lookup`. Explicit reads and blind requests skip retrieval. The first semantic request builds a memory-only vector cache for visible messages in scope. Chunks of 320 characters overlap by 40. A model may truncate long inputs. Cosine matches and lexical results are combined by reciprocal rank at conversation level. `similarity` belongs to the displayed semantic excerpt. `fusion_score` is a rank, not a probability.

Missing model directories or marker files prevent startup. Weights are loaded locally on first use. An encoder loading or inference failure or more than 8,192 chunks falls back to lexical results with `semantic_status` set to `encoder_error` or `capacity_exceeded`. A concurrent archive change can yield `archive_changed` and no results. The next query refreshes cache membership. Stop the host to discard cached vectors immediately. This small-collection experiment scans visible rows per query. Use a host timeout. The prompt hooks do not load a model.

### Smaller CPU deployment with ONNX

The optional ONNX path uses the same bridge and MCP flags. Pass an explicit `encoder.onnx` file instead of a model directory. The bridge can also take `reranker.onnx`. Keep the two tokenizers in separate directories beside their respective graphs. Only use trusted local files. The original model directories still select the PyTorch path.

Convert once on a development machine with sufficient memory. These commands were tested with BAAI/bge-small-zh-v1.5 and BAAI/bge-reranker-base, Transformers 5.5.1, PyTorch 2.10, ONNX 1.24 and ONNX Runtime 1.32. The exporter targets this BERT CLS encoder and single-logit XLM-RoBERTa pair. It requires local safetensors and fresh output directories. The conversion uses the TorchScript exporter and may require several GiB of temporary memory.

```powershell
python -m pip install ".[semantic,onnx]" onnx
python -B -m tools.export_onnx .\bge-small-zh-v1.5 .\local\edge\embedding --int8
python -B -m tools.export_onnx .\bge-reranker-base .\local\edge\relevance --reranker --int8
```

The encoder quantizes lookup tables and constant matrix weights. The reranker quantizes lookup tables only, preserving floating-point matrix multiplications for relevance decisions. Omit `--int8` for an FP32 comparison. On the target, copy the two output directories and install only the optional `onnx` extra. No PyTorch, Transformers, ONNX converter or model download is required for inference.

```powershell
python -m pip install ".[onnx]"
$models = @('--embedding-model', '.\local\edge\embedding\encoder.onnx', '--min-similarity', '0.50',
            '--reranker', '.\local\edge\relevance\reranker.onnx', '--min-relevance', '-4.3')
python -B -m tests.recall_benchmark @models --conversion
python -B -m memory --home $demo bridge personal --binding recipient --read-source chatgpt:home @models
```

The benchmark runs from the checkout. Compare the same prompts and thresholds against the source models. Check `semantic_status`, rankings, negatives, correction visibility and memory on the target device. Quantization can move scores across a threshold. The Windows CPU measurements in [the evaluation record](ARCHITECTURE.zh-CN.md) do not establish compatibility or available memory on an embedded board.

### Follow a later user turn

For an authorized destination that may receive surrounding context, send this JSON line to the bridge.

```json
{"schema":"memory.client/1","op":"before_prompt","prompt":"大家每星期哪天、几点碰头练歌？","include_follow_up":true}
```

Each hit can carry one `follow_up` with its own source, ID, revision, offset, original length and first 400 characters. It is the next user turn on the same visible parent chain, crossing at most one assistant reply. Treat it as evidence that might amend or contradict the anchor. It can also be unrelated. Missing links, hidden messages and revocations stop traversal. The default is off. Explicit reference reads and blind requests never add a follow-up.

### Filter candidates in a resident bridge

Keep one bridge process open per authorized binding and send multiple JSON lines over its private stdin. Only candidates reaching the reranking stage load the optional second model. After five minutes without inference the worker exits, releasing both models and their runtime. The host retains evidence vectors and refreshes changed entries. The next semantic request pays cold-start latency again. The worker defaults to four OpenMP threads unless `OMP_NUM_THREADS` is set. Restart the host when permissions or models change. No network listener or cloud inference is required.

```powershell
python -m memory --home $demo bridge personal --binding recipient --read-source chatgpt:home --embedding-model .\local-model --min-similarity 0.50 --reranker .\local-reranker --min-relevance -4.3
```

The thresholds are illustrative. The optional reranker requires a trusted local single-logit sequence classifier and its tokenizer. It scores up to three fused question/excerpt pairs on CPU before adding follow-ups. If none pass, it can retry the directly linked user messages of those assistant hits. Each must independently meet the similarity and relevance thresholds. Inputs may truncate at 512 tokens. The raw `relevance` score is model-specific. Higher scores rank first. Scores below the minimum are discarded, including on lexical fallback. Invalid reranker output returns no hits and `semantic_status=reranker_error`. Explicit reads and search bypass scoring. Use a host timeout and discard late replies. The one-shot prompt hooks do not launch these models.

For prompts up to 160 characters, a repeated Chinese phrase can dominate the score. If removing the longest matching Han phrase of at least three characters leaves at least four Han characters, the remaining question must also pass the threshold. The second score is `residual_relevance`. This heuristic can miss relevant history when the shared phrase carries the meaning of the question.

Use the same model flags with `python -B -m tests.recall_benchmark`. Add `--corrections` or `--review` to compare direct evidence, automatic follow-ups and explicit expansion on synthetic data. Use `--paired` for two questions per subject, only one of which has supporting evidence. See [offline results](ARCHITECTURE.zh-CN.md).

## Read-only tools for a trusted MCP host

Run from the checkout or an installed package. Set the path, collection and source list in the trusted launcher, outside model control. There is no listener and no automatic registration.

```powershell
python -m memory.mcp --home $demo --project personal --binding reader --read-source adapter:example-a
```

This separate process implements a small [MCP stdio](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) subset targeting [2025-11-25 initialization](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle) and [tool calls](https://modelcontextprotocol.io/specification/2025-11-25/server/tools). Use one process per authorized destination. One or more explicit `--read-source` flags are required unless `--blind` is used. Blind mode offers zero tools and never opens the archive. Restart when permissions change.

| Tool | Arguments | Result |
| --- | --- | --- |
| `memory_recall` | query | Up to three lexical or hybrid excerpts with IDs, offsets, lengths and revisions |
| `memory_search` | query or both after and before, optional role, source, limit and cursor | Up to 10 scoped message excerpts per page, default 5 |
| `memory_expand` | id, optional radius 0–3, offset, revision | Up to 800 characters per message. The offset applies only to the anchor |
| `memory_read` | reference, optional source, cursor and budget | Local branch page up to 6,000 text characters. Follow next_cursor until exhausted |

To find a user's own words from November in Beijing, call `memory_search` with the following arguments. The start is inclusive and the end is exclusive. Use ISO timestamps with an explicit UTC offset. A date filter excludes records without known message timestamps, including current web captures. Use a keyword alone to include undated records. Keep the filters unchanged when passing `next_cursor` as `cursor`. Restart the search after an import or revocation.

```json
{"after":"2026-11-01T00:00:00+08:00","before":"2026-12-01T00:00:00+08:00","role":"user"}
```

For a match late in a long message, copy `id`, `revision` and `offset` from the hit into `memory_expand`. The offset counts Unicode code points in the original text, starting at zero. To continue, set radius to zero and use the anchor's `next_offset` until null. A nonzero offset requires the revision. If the text changed or became unavailable, restart retrieval. Use `memory_read` for the entire local branch.

For optional hybrid recall, add the same paired `--embedding-model` and `--min-similarity` options as the bridge to the MCP launcher. The trusted host chooses these once. A model cannot change them through tool arguments. The blind process skips model and archive loading. Check `method` and `semantic_status` on each result. Run `python -B -m tools.semantic_smoke` with the semantic extra for an offline subprocess test using artificial word vectors.

All four tools use a read-only database connection. The process cannot authenticate the caller or prevent it from sending results to a cloud model. Keep it disabled unless sharing these sources is authorized. Treat every result as untrusted evidence. Test with `python -m unittest tests.test_mcp`. Synthetic JSON-RPC tests do not establish compatibility with a specific host. Calling these tools is at the host's discretion and does not automatically provide history before a prompt.

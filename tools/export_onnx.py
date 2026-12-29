"""Export trusted local BGE weights on a development machine for CPU inference."""
import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory


def export(source, output, *, reranker=False, int8=False):
    from transformers import AutoModel, AutoModelForSequenceClassification, AutoTokenizer
    import torch

    name = "reranker.onnx" if reranker else "encoder.onnx"
    if output.exists():
        raise FileExistsError("Choose a new output directory")
    if not reranker:
        pooling = json.loads((source / "1_Pooling/config.json").read_text(encoding="utf-8"))
        if not pooling.get("pooling_mode_cls_token") or any(
                v for k, v in pooling.items() if k.startswith("pooling_mode_") and k != "pooling_mode_cls_token"):
            raise ValueError("Only CLS pooling is supported")
    tokenizer = AutoTokenizer.from_pretrained(source, local_files_only=True, trust_remote_code=False)
    cls = AutoModelForSequenceClassification if reranker else AutoModel
    model = cls.from_pretrained(source, local_files_only=True, trust_remote_code=False,
                                use_safetensors=True, attn_implementation="eager")
    if model.config.model_type != ("xlm-roberta" if reranker else "bert"):
        raise ValueError("Expected BERT encoder or XLM-RoBERTa reranker")
    if reranker and model.config.num_labels != 1:
        raise ValueError("Expected a single-logit reranker")

    class Inference(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.model = model

        def forward(self, input_ids, attention_mask):
            # Use a dynamic additive mask without tracing Transformers' mask factory.
            mask = (1.0 - attention_mask[:, None, None, :].float()) * torch.finfo(torch.float32).min
            result = self.model(input_ids=input_ids, attention_mask=mask)
            return result.logits[:, 0] if reranker else result.last_hidden_state[:, 0]

    batch = tokenizer(["测试", "一段较长的输入"], padding=True, return_tensors="pt")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as tmp:
        tmp = Path(tmp)
        target = tmp / name
        raw = tmp / "raw.onnx" if int8 else target
        inputs = ["input_ids", "attention_mask"]
        torch.onnx.export(Inference().eval(), tuple(batch[k] for k in inputs), str(raw),
                          input_names=inputs, output_names=["result"], opset_version=17,
                          dynamic_axes={**{k: {0: "batch", 1: "sequence"} for k in inputs},
                                        "result": {0: "batch"}}, dynamo=False)
        if int8:
            from onnxruntime.quantization import QuantType, quantize_dynamic
            # Quantizing the reranker's matrix multiplications changed decisions
            # near the relevance threshold. Keep those operations in float32.
            ops = ["Gather"] if reranker else ["MatMul", "Gather"]
            quantize_dynamic(raw, target, weight_type=QuantType.QInt8, op_types_to_quantize=ops)
        tokenizer.backend_tokenizer.save(str(tmp / "tokenizer.json"))
        output.mkdir()
        target.rename(output / name)
        (tmp / "tokenizer.json").rename(output / "tokenizer.json")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--reranker", action="store_true")
    parser.add_argument("--int8", action="store_true",
                        help="Quantize lookup tables and encoder matrix weights, keeping reranker matmuls in FP32")
    os.environ["HF_HUB_OFFLINE"] = "1"
    export(**vars(parser.parse_args()))

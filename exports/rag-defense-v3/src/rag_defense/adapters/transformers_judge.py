"""Optional worker backend for a caller-provisioned Transformers snapshot."""
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class TransformersJudgeFactory:
    model_path: Path
    device: str
    dtype: str

    def __call__(self):
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        path = self.model_path.resolve(strict=True)
        if not path.is_dir():
            raise ValueError("a local Transformers snapshot directory is required")
        tok = AutoTokenizer.from_pretrained(path, local_files_only=True)
        if tok.pad_token_id is None:
            tok.pad_token = tok.eos_token
        model = AutoModelForCausalLM.from_pretrained(
            path, dtype=self.dtype, local_files_only=True,
        ).to(self.device).eval()
        eos = model.generation_config.eos_token_id
        eos_ids = (eos,) if isinstance(eos, int) else (eos or ())

        def handle(job):
            if job["task"] != "judge":
                raise ValueError("unsupported operation")
            ids = torch.tensor([job["ids"]], dtype=torch.long, device=model.device)
            with torch.inference_mode():
                tokens = model.generate(
                    input_ids=ids, attention_mask=torch.ones_like(ids), do_sample=False,
                    max_new_tokens=job["limit"], pad_token_id=tok.pad_token_id,
                )[0, ids.shape[1]:]
            ended = len(tokens) > 0 and tokens[-1].item() in eos_ids
            return {"text": tok.decode(tokens, skip_special_tokens=True).strip(),
                    "output_tokens": len(tokens),
                    "truncated": len(tokens) >= job["limit"] and not ended}

        return handle

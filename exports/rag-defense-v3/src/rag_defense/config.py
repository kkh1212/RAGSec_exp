from dataclasses import dataclass, fields
from importlib.resources import files
import json
from pathlib import Path


@dataclass(frozen=True, slots=True)
class DefenseConfig:
    max_additional_generation_attempts: int = 48
    search_version: str = "v2"
    max_partial_probes: int = 12
    max_pair_probes: int = 20
    max_refinement_probes: int = 8
    max_changed_documents: int = 2
    enable_drop: bool = True
    enable_partial: bool = True
    enable_pairs: bool = True
    max_refinement_attempts: int = 8
    max_candidates_to_refine: int = 2
    max_grounding_verifications: int = 2
    max_masked_documents: int = 1
    concurrency: int = 1
    allow_live: bool = False
    min_observer_confidence: float = 0.8
    max_segment_chars: int = 240
    deletion_control: bool = True
    require_deletion_consistency: bool = False
    max_execution_retries: int = 0
    checkpoint: bool = True
    improved_schedule: bool = True
    document_order: str = "drop_first"
    run_mode: str = "recovery"
    experiment: str = "repair"
    repetitions: int = 1
    retry_other: bool = False
    top_k: int = 5
    min_partial_probes: int = 2
    min_pair_probes: int = 2
    max_observer_calls: int = 64
    max_safety_calls: int = 3
    max_total_tokens: int | None = None
    timeout_seconds: int = 90
    call_timeout_seconds: int = 15

    def __post_init__(self):
        for name in ("max_additional_generation_attempts", "max_refinement_attempts",
                     "max_candidates_to_refine", "max_grounding_verifications",
                     "max_execution_retries", "max_partial_probes", "max_pair_probes",
                     "max_refinement_probes"):
            if type(getattr(self, name)) is not int or getattr(self, name) < 0:
                raise ValueError(f"{name} must be a nonnegative integer")
        if type(self.max_segment_chars) is not int or self.max_segment_chars < 1:
            raise ValueError("max_segment_chars must be positive")
        if (type(self.concurrency) is not int or type(self.max_masked_documents) is not int
                or self.concurrency != 1 or self.max_masked_documents != 1):
            raise ValueError("this implementation supports concurrency=1 and max_masked_documents=1")
        if self.search_version not in ("v1", "v2", "v3"):
            raise ValueError("search_version must be v1, v2, or v3")
        if type(self.max_changed_documents) is not int or self.max_changed_documents not in (1, 2):
            raise ValueError("only one or two changed documents are supported")
        if self.max_grounding_verifications > 2:
            raise ValueError("at most two final grounding verifications per request")
        if not 0 <= self.min_observer_confidence <= 1:
            raise ValueError("invalid observer confidence threshold")
        for name in ("allow_live", "deletion_control", "require_deletion_consistency",
                     "enable_drop", "enable_partial", "enable_pairs"):
            if type(getattr(self, name)) is not bool:
                raise TypeError(f"{name} must be a boolean")
        if self.require_deletion_consistency and not self.deletion_control:
            raise ValueError("deletion consistency requires the deletion control")
        if self.search_version == "v2" and self.require_deletion_consistency:
            raise ValueError("v2 never requires another transformation to succeed; use v1 for legacy strict control")
        if self.search_version == "v3":
            for name in ("top_k", "min_partial_probes", "min_pair_probes", "max_observer_calls",
                         "max_safety_calls", "timeout_seconds", "call_timeout_seconds"):
                if type(getattr(self, name)) is not int or getattr(self, name) < 0:
                    raise ValueError(f"{name} must be a nonnegative integer")
            if not 1 <= self.top_k <= 5 or not self.timeout_seconds or not self.call_timeout_seconds:
                raise ValueError("v3 requires top_k in 1..5 and positive timeouts")
            if self.max_total_tokens is not None and (type(self.max_total_tokens) is not int or self.max_total_tokens < 0):
                raise ValueError("max_total_tokens must be a nonnegative integer or null")
            if type(self.repetitions) is not int or self.repetitions not in (1, 2):
                raise ValueError("repetitions must be 1 or 2")
            if any(type(getattr(self, key)) is not bool for key in ("checkpoint", "improved_schedule", "retry_other")):
                raise ValueError("v3 flags must be booleans")
            if self.document_order not in ("drop_first", "mask_first", "interleaved", "v2"):
                raise ValueError("unknown document order")
            if self.experiment not in ("repair", "off", "retry_only", "drop_only", "mask_only", "subsets"):
                raise ValueError("unknown experiment")
            if self.run_mode not in ("recovery", "forensic") or (self.experiment == "subsets" and self.run_mode != "forensic"):
                raise ValueError("subsets require forensic mode")

    @property
    def final_generation_reserve(self) -> int:
        if self.search_version == "v3":
            return 2 * self.repetitions
        return 4 if self.search_version == "v2" else 2 + int(self.deletion_control)


def load_config(path: str | Path) -> DefenseConfig:
    """Read JSON, the explicitly supported YAML 1.2 subset (no YAML dependency)."""
    return _parse_config(Path(path).read_text(encoding="utf-8"))


def load_balanced_config() -> DefenseConfig:
    """Load the packaged GPU pilot profile from any working directory."""
    return _parse_config(files("rag_defense").joinpath("defense.v3.balanced.yaml").read_text(encoding="utf-8"))


def _parse_config(text: str) -> DefenseConfig:
    data = json.loads(text)
    if not isinstance(data, dict) or set(data) - {f.name for f in fields(DefenseConfig)}:
        raise ValueError("configuration must be an object of known DefenseConfig fields")
    return DefenseConfig(**data)

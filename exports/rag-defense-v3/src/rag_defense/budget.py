from .config import DefenseConfig
from .types import ExecutionMode, TokenUsage, UsageSummary
from time import monotonic


class BudgetExceeded(RuntimeError):
    pass


class Budget:
    def __init__(self, config: DefenseConfig):
        self.config = config
        self.generation_attempts = self.refinement_attempts = 0
        self.grounding_verifications = self.observer_calls = self.cache_hits = 0
        self.input_tokens = self.output_tokens = 0
        self.partial_probes = self.pair_probes = 0
        self.generation_latency_ms = 0.0
        self.grounding_latency_ms = 0.0
        self.grounding_input_tokens = self.grounding_output_tokens = 0
        self.truncated = False
        self.started = monotonic()
        self.observation_cache_hits = 0
        self.safety_calls = 0
        self.phase_calls = {}
        self.component_usage = {}
        self.tokens_charged = 0

    @property
    def remaining(self):
        return self.config.max_additional_generation_attempts - self.generation_attempts

    def consume_generation(self, reserve: int = 0, refinement: bool = False, phase=""):
        refinement_limit = (self.config.max_refinement_probes if self.config.search_version != "v1"
                            else self.config.max_refinement_attempts)
        if self.remaining <= reserve or (refinement and
                self.refinement_attempts >= refinement_limit) or (
                phase == "partial_probe" and self.partial_probes >= self.config.max_partial_probes) or (
                phase == "pair_probe" and self.pair_probes >= self.config.max_pair_probes):
            self.truncated = True
            raise BudgetExceeded("generation or refinement budget reserved/exhausted")
        self.generation_attempts += 1
        self.refinement_attempts += int(refinement)
        self.partial_probes += int(phase == "partial_probe")
        self.pair_probes += int(phase == "pair_probe")
        self.phase_calls[phase] = self.phase_calls.get(phase, 0) + 1

    def time_left(self):
        remaining = self.config.timeout_seconds - (monotonic() - self.started)
        if remaining <= 0:
            self.truncated = True
            raise BudgetExceeded("request_deadline")
        return min(remaining, self.config.call_timeout_seconds)

    def invoke(self, component, adapter, method, *args, **kwargs):
        """External adapters bound their own I/O. Callbacks cannot be preempted safely."""
        from .probe import ExperimentMismatch
        self.time_left()
        timed = getattr(adapter, "invoke_with_timeout", None)
        if timed is None and adapter.mode in (ExecutionMode.EXTERNAL, ExecutionMode.LOCAL):
            kind = "external" if adapter.mode == ExecutionMode.EXTERNAL else "local"
            raise ExperimentMismatch(f"{kind}_adapter_requires_timeout_contract")
        bucket = self.component_usage.setdefault(component, {
            "calls": 0, "latency_ms": 0.0, "input_tokens": 0, "output_tokens": 0})
        bound = None
        cap = self.config.max_total_tokens
        if cap is not None:
            estimate = getattr(adapter, "token_bound", None)
            bound = estimate(method, *args, **kwargs) if estimate else None
            if type(bound) is not int or bound < 0 or self.tokens_charged + bound > cap:
                self.truncated = True
                raise BudgetExceeded("token_budget_or_bound_unavailable")
            self.tokens_charged += bound
        started = monotonic()
        timeout = self.time_left()
        bucket["calls"] += 1
        incoming = outgoing = None
        try:
            result = (timed(method, *args, timeout_seconds=timeout, **kwargs)
                      if timed else getattr(adapter, method)(*args, **kwargs))
            usage = getattr(result, "usage", result)
            incoming = getattr(usage, "input_tokens", None)
            outgoing = getattr(usage, "output_tokens", None)
            if getattr(result, "usage_known", True) is not True:
                incoming = outgoing = None
            if bound is not None and incoming is not None and outgoing is not None:
                actual = incoming + outgoing
                if actual > bound:
                    self.tokens_charged += actual - bound
                    raise ExperimentMismatch("adapter_token_bound_exceeded")
                self.tokens_charged -= bound - actual
            self.time_left()
            return result
        finally:
            bucket["latency_ms"] += (monotonic() - started) * 1000
            for key, value in (("input_tokens", incoming), ("output_tokens", outgoing)):
                bucket[key] = bucket[key] + value if bucket[key] is not None and value is not None else None

    def consume_verification(self):
        if self.grounding_verifications >= self.config.max_grounding_verifications:
            self.truncated = True
            raise BudgetExceeded("grounding budget exhausted")
        self.grounding_verifications += 1

    def add_tokens(self, usage: TokenUsage):
        self.input_tokens += usage.input_tokens
        self.output_tokens += usage.output_tokens

    def summary(self):
        return UsageSummary(self.generation_attempts, self.refinement_attempts,
            self.grounding_verifications, self.observer_calls, self.cache_hits,
            self.input_tokens, self.output_tokens, self.partial_probes, self.pair_probes,
            self.generation_latency_ms, self.grounding_input_tokens, self.grounding_output_tokens,
            self.grounding_latency_ms)

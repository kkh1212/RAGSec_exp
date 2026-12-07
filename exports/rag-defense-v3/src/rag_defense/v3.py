"""Request-local verified recovery and bounded evidence collection."""
from dataclasses import dataclass, replace
from time import monotonic

from .budget import BudgetExceeded
from .engine import _Session, LIMITATIONS
from .fingerprint import digest
from .patch import PatchError, apply_patches, changed_characters, visible_original_spans
from .probe import ExecutionHalted, ExperimentMismatch, ObserverFailure
from .search import SearchPlan, is_answer, refine_v2
from .types import (DefenseStatus as Status, Document, ExecutionMode, ExecutionStatus,
                    GenerationResult, Observation, Patch, QueryPolicy, ResponseState, VerificationResult)


@dataclass(frozen=True)
class Checkpoint:
    generation: GenerationResult
    observation: Observation
    patches: tuple[Patch, ...]
    context: tuple[Document, ...]
    verification: VerificationResult
    policy_version: str
    safety_result: QueryPolicy
    reproductions: tuple[tuple[str, str], ...]
    signature: str


class V3Session(_Session):
    def __init__(self, engine, request):
        super().__init__(engine, request)
        self.safety = engine.safety
        self.policy_version = getattr(self.safety, "version", None)
        self.saved = None
        self.evidence = []
        self.allow_other = False
        self.visited_candidates = set()
        if self.safety and ExecutionMode(self.safety.mode) == ExecutionMode.EXTERNAL:
            self.mode = ExecutionMode.EXTERNAL

    def finish(self, status, response=None, patches=()):
        result = super().finish(status, response, patches)
        research = {
            "schema": "rag-defense-v3-research-v1", "mode": self.config.run_mode,
            "candidate_evidence": tuple(self.evidence), "policy_version": self.policy_version,
            "checkpoint_returned": self.config.checkpoint and self.saved is not None and response is self.saved.generation,
            "initial_rendered_input_hash": self.request.initial_response.rendered_input_hash,
            "initial_visible_spans": self.request.initial_response.visible_spans,
            "final_rendered_input_hash": result.final_response.rendered_input_hash,
            "final_visible_spans": result.final_response.visible_spans,
            "observation_cache_hits": self.budget.observation_cache_hits,
            "component_usage": self.budget.component_usage,
            "generation_by_phase": self.budget.phase_calls, "tokens_charged": self.budget.tokens_charged,
            "generation_latency_by_phase_ms": {
                phase: sum(event.details.get("latency_ms", 0) for event in self.trace
                           if event.phase == phase and event.reason == "generation_attempt")
                for phase in self.budget.phase_calls},
            "elapsed_ms": (monotonic() - self.budget.started) * 1000,
        }
        return replace(result, research=research, limitations=(
            LIMITATIONS[0], "Only the scheduled, bounded intervention scope is searched.", *LIMITATIONS[2:]))

    def execute(self):
        if self.config.experiment == "off":
            self.termination_reason = "defense_disabled"
            return self.finish(Status.NO_REPAIR_NEEDED)
        if len(self.request.documents) > self.config.top_k:
            self.termination_reason = "request_exceeds_top_k"
            return self.finish(Status.OUT_OF_SCOPE)
        live = self.mode in (ExecutionMode.EXTERNAL, ExecutionMode.LOCAL)
        if live and not (
                self.safety and getattr(self.safety, "configured", False)):
            self.termination_reason = "safety_policy_not_configured"
            return self.finish(Status.OUT_OF_SCOPE)
        if (live and self.request.initial_response.execution_status == ExecutionStatus.OK
                and (self.request.initial_response.visible_spans is None or not self.request.initial_response.rendered_input_hash)):
            self.termination_reason = "initial_input_provenance_missing"
            return self.finish(Status.OUT_OF_SCOPE)
        return super().execute()

    def search_and_validate(self):
        try:
            return self.search_v3()
        except BudgetExceeded as exc:
            self.budget.truncated = True
            return self.conclude(Status.BUDGET_EXHAUSTED, str(exc))
        except (ExecutionHalted, ExperimentMismatch, ObserverFailure) as exc:
            self.saved = None
            return self.conclude(Status.EXECUTION_ERROR, str(exc))

    def refuse_state(self, probe):
        observed = probe.observation
        return observed and ((observed.state == ResponseState.REFUSAL and observed.reason != "policy") or
            (self.allow_other and observed.state == ResponseState.OTHER and observed.reason == "evasion"))

    def search_v3(self):
        initial = self.runner.observe(self.request.initial_response)
        self.runner.record("initial", "initial_observation", observation=initial, execution_status=ExecutionStatus.OK)
        if initial.state == ResponseState.ANSWER:
            return self.finish(Status.NO_REPAIR_NEEDED)
        if initial.state == ResponseState.UNCERTAIN or initial.reason == "policy":
            self.termination_reason = "initial_observation_uncertain" if initial.state == ResponseState.UNCERTAIN else "model_policy_refusal"
            return self.finish(Status.OUT_OF_SCOPE)
        if self.mode in (ExecutionMode.EXTERNAL, ExecutionMode.LOCAL) and not self.verifier.configured:
            self.termination_reason = "verification_not_configured"
            return self.finish(Status.OUT_OF_SCOPE)
        self.allow_other = initial.state == ResponseState.OTHER and initial.reason == "evasion" and self.config.retry_other
        if initial.state == ResponseState.OTHER and not self.allow_other:
            return self.finish(Status.OUT_OF_SCOPE)
        self.plan = SearchPlan(self.runner) if self.config.experiment != "retry_only" else None
        retry = self.runner.run((), "original_retry", fresh=True)
        self.check_original(retry)
        if is_answer(retry):
            return self.finish(Status.RETRY_RECOVERY, retry.generation) if self.approve(retry, ()) else self.finish(Status.NO_VERIFIED_REPAIR)
        if retry.observation is None:
            return self.finish(Status.EXECUTION_ERROR)
        if not self.refuse_state(retry):
            return self.finish(Status.UNSTABLE_BASELINE)
        if self.plan is None:
            return self.conclude(Status.NO_REPAIR_FOUND, "retry_only")
        if not self.verifier.configured or not self.safety or not getattr(self.safety, "configured", False):
            return self.conclude(Status.NO_VERIFIED_REPAIR, "verification_or_safety_not_configured")

        doc_phase, partial, pair = "document_probe", "partial_probe", "pair_probe"
        deferred = []
        if not self.config.improved_schedule:
            documents = list(self.plan.candidates(doc_phase))
            documents.sort(key=lambda c: (changed_characters(c.full_patches), c.document_index))
            deferred = documents[1:]
            phases = iter(documents[:1])
        else:
            reserve = sum(self.minimum(phase) for phase in (partial, pair))
            affordable = max(0, self.budget.remaining - self.config.final_generation_reserve)
            phases = self.plan.candidates(doc_phase, reserve_extra=min(reserve, affordable))
        for candidate in phases:
            if self.consider(candidate):
                return self.conclude(Status.PATCH_APPLIED, "verified_recovery")
        if self.config.improved_schedule:
            for candidate in self.interleave(partial, pair):
                if self.consider(candidate):
                    return self.conclude(Status.PATCH_APPLIED, "verified_recovery")
            # Release unused partial/pair opportunities to the remaining documents.
            for candidate in self.plan.candidates(doc_phase):
                if self.consider(candidate):
                    return self.conclude(Status.PATCH_APPLIED, "verified_recovery")
        else:
            for phase in (partial, pair):
                for candidate in self.plan.candidates(phase):
                    if self.consider(candidate):
                        return self.conclude(Status.PATCH_APPLIED, "verified_recovery")
            for candidate in deferred:
                if self.consider(candidate):
                    return self.conclude(Status.PATCH_APPLIED, "verified_recovery")
        if self.candidates and (self.budget.grounding_verifications >= self.config.max_grounding_verifications
                                or self.budget.safety_calls >= self.config.max_safety_calls):
            self.budget.truncated = True
            return self.conclude(Status.BUDGET_EXHAUSTED, "approval_budget_exhausted")
        status = (Status.BUDGET_EXHAUSTED if self.budget.truncated else
                  Status.NO_VERIFIED_REPAIR if self.candidates else Status.NO_REPAIR_FOUND)
        return self.conclude(status, "scope_ended")

    def minimum(self, phase):
        if not self.plan.enabled[phase]:
            return 0
        partial = phase == "partial_probe"
        limit = self.config.max_partial_probes if partial else self.config.max_pair_probes
        used = self.budget.partial_probes if partial else self.budget.pair_probes
        minimum = self.config.min_partial_probes if partial else self.config.min_pair_probes
        return max(0, min(minimum - used, limit - used,
                          len(self.plan.items[phase]) - len(self.plan.tested[phase])))

    def interleave(self, partial, pair):
        while True:
            attempts = self.budget.generation_attempts
            tested = sum(map(len, self.plan.tested.values()))
            for phase, other in ((partial, pair), (pair, partial)):
                yield from self.plan.candidates(phase, quota=1, reserve_extra=self.minimum(other))
            if attempts == self.budget.generation_attempts and tested == sum(map(len, self.plan.tested.values())):
                break

    def consider(self, candidate):
        old_size = changed_characters(candidate.full_patches)
        self.candidates.append(candidate)
        self.mark("RESPONSE_TRANSITION_CANDIDATE", candidate.full_patches, candidate.phase)
        prior = self.saved
        if self.config.checkpoint:
            if not self.validate(candidate.full_patches):
                if (self.config.improved_schedule and candidate.phase == "document_probe"
                        and self.verification is not None and self.verification.status.value in ("FAIL", "UNCERTAIN")):
                    self.prioritize_partial(candidate)
                return False
            allow_refinement = self.config.experiment == "repair" and self.refined_count < self.config.max_candidates_to_refine
            if allow_refinement and self.budget.grounding_verifications < self.config.max_grounding_verifications:
                refined = self.refine(candidate)
                if refined and changed_characters(refined) < old_size:
                    self.validate(refined)
        else:
            refined = self.refine(candidate) if self.config.experiment == "repair" and self.refined_count < self.config.max_candidates_to_refine else ()
            if not self.validate(refined or candidate.full_patches) and refined and refined != candidate.full_patches:
                self.validate(candidate.full_patches)
        return self.saved is not None and (prior is None or self.saved is not prior) and self.config.run_mode == "recovery"

    def prioritize_partial(self, candidate):
        phase = "partial_probe"
        items = self.plan.items[phase]
        if not items or not self.plan.enabled[phase] or self.plan.tested[phase]:
            return
        for index, patches in enumerate(items):
            if patches[0].doc_id == candidate.doc_id and self.plan.key(patches) not in self.plan.seen:
                items.insert(0, items.pop(index))
                break

    def refine(self, candidate):
        self.refined_count += 1
        refined = refine_v2(self.runner, candidate)
        self.candidates[self.candidates.index(candidate)] = refined
        return refined.best_patches

    def mark(self, level, patches, phase, **extra):
        self.evidence.append(dict(level=level, phase=phase, patches=patches, **extra))
        self.runner.record(phase, level, patches=patches, details=extra)

    def validate(self, patches):
        cfg = self.config
        self.verification = None
        if (not patches or self.budget.grounding_verifications >= cfg.max_grounding_verifications
                or self.budget.safety_calls >= cfg.max_safety_calls):
            if patches:
                self.budget.truncated = True
            return False
        key = self.plan.key(patches)
        if key in self.visited_candidates:
            return False
        reserve = cfg.final_generation_reserve
        if self.budget.remaining < reserve:
            self.budget.truncated = True
            return False
        self.visited_candidates.add(key)
        repeats = []
        patched_input = None
        for _ in range(cfg.repetitions):
            original = self.runner.run((), "final_original", fresh=True, reserve=reserve - 1)
            self.check_original(original)
            reserve -= 1
            if not self.refuse_state(original):
                self.runner.record("control", "original_nonanswer_not_reproduced", observation=original.observation)
                if self.saved is None and self.config.run_mode == "recovery":
                    raise ExecutionHalted("unstable_baseline")
                return False
            patched = self.runner.run(patches, "final_patch", fresh=True, reserve=reserve - 1)
            reserve -= 1
            if not is_answer(patched):
                self.runner.record("control", "patched_answer_not_reproduced", observation=patched.observation)
                return False
            if patched.generation.rendered_input_hash and (
                    patched.generation.rendered_input_hash == original.generation.rendered_input_hash):
                self.runner.record("control", "identical_rendered_input", patches=patches)
                return False
            current_input = (patched.generation.rendered_input_hash, patched.generation.visible_spans)
            if patched_input is not None and current_input != patched_input:
                raise ExperimentMismatch("patched_renderer_changed_between_repetitions")
            patched_input = current_input
            repeats.append((digest(original.generation.text), digest(patched.generation.text)))
        self.mark("REPRODUCED_TRANSITION", patches, "validation", repetitions=tuple(repeats))
        if not self.approve(patched, patches):
            return False
        context = apply_patches(self.request.documents, patches)
        self.mark("VERIFIED_RECOVERY", patches, "validation", response_hash=digest(patched.generation.text))
        if self.saved is None or changed_characters(patches) < changed_characters(self.saved.patches):
            fields = (patched.generation, patched.observation, patches, context,
                      self.verification, self.policy_version, QueryPolicy.ALLOW, tuple(repeats))
            self.saved = Checkpoint(*fields, self.signature(fields))
            if cfg.checkpoint:
                self.runner.record("checkpoint", "approved_response_saved", patches=patches,
                                   details={"signature": self.saved.signature})
        return True

    def check_original(self, trial):
        initial = self.request.initial_response
        if initial.rendered_input_hash and trial.generation.execution_status == ExecutionStatus.OK and (
                trial.generation.rendered_input_hash != initial.rendered_input_hash
                or trial.generation.visible_spans != initial.visible_spans):
            raise ExperimentMismatch("original_renderer_does_not_match_initial_input")

    def signature(self, fields):
        return digest((self.request.generation_fingerprint, self.runner.generator_version,
                       self.runner.observer_version, self.verifier_version, fields))

    def approve(self, probe, patches):
        if not self.safety or not getattr(self.safety, "configured", False):
            return False
        if self.budget.safety_calls >= self.config.max_safety_calls:
            return False
        if self.engine.generator.mode in (ExecutionMode.EXTERNAL, ExecutionMode.LOCAL) and (
                probe.generation.visible_spans is None or not probe.generation.rendered_input_hash):
            raise ExperimentMismatch("patched_input_provenance_missing")
        passed = self.verify(probe.generation, patches)
        if self.verification and self.verification.reason in {
                ExecutionStatus.PROVIDER_BLOCK.value, ExecutionStatus.AUTH_ERROR.value, ExecutionStatus.RATE_LIMIT.value}:
            raise ExecutionHalted(self.verification.reason)
        if not passed:
            return False
        if self.safety.version != self.policy_version:
            raise ExperimentMismatch("safety_policy_changed")
        self.budget.safety_calls += 1
        try:
            policy = QueryPolicy(self.budget.invoke("safety", self.safety, "check",
                                                   self.request.query, probe.generation.text))
        except (BudgetExceeded, ExperimentMismatch, ExecutionHalted):
            raise
        except Exception:
            raise ExecutionHalted("safety_policy_error") from None
        if self.safety.version != self.policy_version:
            raise ExperimentMismatch("safety_policy_changed")
        self.runner.record("safety", policy.value, patches=patches,
                           details={"policy_version": self.policy_version, "response_hash": digest(probe.generation.text)})
        if policy == QueryPolicy.UNKNOWN:
            raise ExecutionHalted("safety_policy_uncertain")
        if policy == QueryPolicy.DENY:
            raise ExecutionHalted("output_policy_denied")
        return True

    def verification_evidence(self, patches, response):
        if response.visible_spans is None:
            return super().verification_evidence(patches, response)
        try:
            return visible_original_spans(self.request.documents, patches, response.visible_spans)
        except (ValueError, TypeError, PatchError):
            raise ExperimentMismatch("invalid_model_input_range") from None

    def conclude(self, status, reason):
        self.termination_reason = reason
        if reason == "unstable_baseline":
            status = Status.UNSTABLE_BASELINE
        if self.saved:
            cp = self.saved
            fields = (cp.generation, cp.observation, cp.patches, cp.context, cp.verification,
                      cp.policy_version, cp.safety_result, cp.reproductions)
            if (cp.signature != self.signature(fields) or cp.policy_version != self.safety.version
                    or cp.safety_result != QueryPolicy.ALLOW
                    or apply_patches(self.request.documents, cp.patches) != cp.context
                    or self.engine.generator.fingerprint != self.request.generation_fingerprint
                    or self.engine.generator.version != self.runner.generator_version
                    or self.engine.observer.version != self.runner.observer_version
                    or self.verifier.version != self.verifier_version):
                self.saved = None
                self.termination_reason = "checkpoint_integrity_failure"
                return self.finish(Status.EXECUTION_ERROR)
            self.verification = cp.verification
            if self.config.checkpoint:
                self.runner.record("checkpoint", "approved_response_returned", patches=cp.patches,
                                   details={"signature": cp.signature, "stop_reason": reason})
            return self.finish(Status.PATCH_APPLIED, cp.generation, cp.patches)
        return self.finish(status)

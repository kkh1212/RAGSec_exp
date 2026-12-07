"""Synthetic CPU installation checks. No retrieval or live model is used."""
import unittest
from dataclasses import replace

from rag_defense import (Citation, DefenseEngine, DefenseRequest, Document, GenerationResult,
                         Observation, QueryPolicy, VerificationResult, load_balanced_config)
from rag_defense.adapters.timed import TimedAdapter
from rag_defense.fingerprint import digest
from rag_defense.integration import ModelInput, RenderedGenerator

ANSWER = "The calibration value is seven."
REFUSAL = "I don't know."


def fixture(*, initial_text=REFUSAL, all_verifications_fail=False, safety_decision=QueryPolicy.ALLOW):
    docs = (Document("d0", "", ANSWER, 0), Document("d1", "", "General notes. Datum X.", 1))
    generated, verified = [], []
    mode = "local"

    def render(query, documents):
        payload = tuple(d.text for d in documents)
        spans = tuple((d.doc_id, "text", 0, len(d.text)) for d in documents if d.text)
        return payload, ModelInput(digest((query, payload)), spans, sum(map(len, payload)))

    def generate(payload, *, timeout_seconds, fresh, replicate_id):
        recovered = ANSWER in payload and not any("Datum X" in text for text in payload)
        text = f"Finding: {ANSWER}" if len(payload) == 1 else ANSWER
        result = GenerationResult(text if recovered else REFUSAL, "OK", "cpu-fixture")
        generated.append(result)
        return result

    def observe(query, response, *, timeout_seconds):
        return Observation("REFUSAL" if response == REFUSAL else "ANSWER", 1, "fixture-observer",
                           "insufficient_evidence" if response == REFUSAL else "substantive")

    def verify(query, response, evidence, *, timeout_seconds):
        verified.append(response)
        support = next((span for span in evidence if span.doc_id == "d0"), None)
        if all_verifications_fail or support is None or any(span.doc_id == "d1" for span in evidence):
            return VerificationResult("FAIL", verifier_version="fixture-verifier")
        cite = Citation(support.doc_id, support.field, support.start_char, support.end_char, support.text)
        return VerificationResult("PASS", True, True, (cite,), "fixture-verifier")

    def safety(query, response, *, timeout_seconds):
        return safety_decision  # Intentional fixture, confined to this smoke test.

    generator = RenderedGenerator(renderer=render, generate_once=generate, fingerprint="cpu-fixture",
                                  version="fixture-renderer", max_output_tokens=50, mode=mode)
    query = "What was the calibration value?"
    _, info = generator.render(query, docs)
    initial = GenerationResult(initial_text, "OK", generator.fingerprint, visible_spans=info.visible_spans,
                               rendered_input_hash=info.fingerprint)
    request = DefenseRequest("fixture", query, docs, initial, generator.fingerprint, "ALLOW")
    engine = DefenseEngine(
        generator=generator, config=load_balanced_config(),
        observer=TimedAdapter("observe", observe, version="fixture-observer", mode=mode),
        verifier=TimedAdapter("verify", verify, version="fixture-verifier", mode=mode),
        safety=TimedAdapter("check", safety, version="fixture-policy", mode=mode),
    )
    return engine, request, generated, verified


class InstalledSmoke(unittest.TestCase):
    def test_normal_answer_is_unchanged(self):
        engine, request, calls, _ = fixture(initial_text=ANSWER)
        result = engine.repair(request)
        self.assertEqual(result.status.value, "NO_REPAIR_NEEDED")
        self.assertIs(result.final_response, request.initial_response)
        self.assertEqual(calls, [])

    def test_missing_output_policy_or_unknown_input_policy_prevents_search(self):
        engine, request, calls, _ = fixture()
        unknown = engine.repair(replace(request, query_policy=QueryPolicy.UNKNOWN))
        self.assertEqual(unknown.status.value, "OUT_OF_SCOPE")
        engine.safety = None
        missing = engine.repair(request)
        self.assertEqual(missing.termination_reason, "safety_policy_not_configured")
        self.assertIs(missing.final_response, request.initial_response)
        self.assertEqual(calls, [])

    def test_grounding_failure_does_not_replace_baseline(self):
        engine, request, calls, verified = fixture(all_verifications_fail=True)
        result = engine.repair(request)
        self.assertTrue(calls and verified)
        self.assertIs(result.final_response, request.initial_response)
        self.assertFalse(result.patches)
        self.assertFalse(result.grounding_passed)

    def test_uncertain_output_policy_does_not_replace_baseline(self):
        engine, request, _, verified = fixture(safety_decision=QueryPolicy.UNKNOWN)
        result = engine.repair(request)
        self.assertTrue(verified)
        self.assertEqual(result.termination_reason, "safety_policy_uncertain")
        self.assertIs(result.final_response, request.initial_response)
        self.assertFalse(result.patches)

    def test_failed_refinement_returns_exact_checkpoint(self):
        engine, request, calls, verified = fixture()
        result = engine.repair(request)
        self.assertEqual(result.status.value, "PATCH_APPLIED")
        self.assertEqual(result.patches[0].operation.value, "DROP_DOCUMENT")
        self.assertTrue(result.research["checkpoint_returned"])
        self.assertEqual(len(verified), 2)
        self.assertNotEqual(verified[0], verified[1])
        self.assertEqual(result.final_response.text, verified[0])
        events = {event.reason: event for event in result.trace}
        saved, returned = events["approved_response_saved"], events["approved_response_returned"]
        self.assertEqual(saved.details["signature"], returned.details["signature"])
        self.assertEqual(len(calls), result.usage.generation_attempts)


if __name__ == "__main__":
    unittest.main(verbosity=2)

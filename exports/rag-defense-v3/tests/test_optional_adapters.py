"""Standard-library tests for the portable worker and strict judge adapters."""
from time import monotonic, sleep
import unittest

from rag_defense import QueryPolicy, RemainingSpan
from rag_defense.adapters.local_judges import LocalObserver, LocalPolicy, LocalVerifier
from rag_defense.adapters.local_worker import LocalWorker
from rag_defense.budget import BudgetExceeded


def worker_factory():
    def handle(job):
        if job.get("wait"):
            sleep(2)
        return job
    return handle


class Tokenizer:
    chat_template = "fixture"
    backend_tokenizer = None

    def __init__(self):
        self.backend_tokenizer = self

    def to_str(self):
        return "fixture-tokenizer"


class JudgeRuntimeFixture:
    model_identity = "fixture"
    tok = Tokenizer()
    context = 256

    def __init__(self, response):
        self.response = response

    def infer(self, *args):
        return self.response, 1, 1, {}


class PortableAdapters(unittest.TestCase):
    def test_worker_stops_at_deadline_and_cannot_be_reused(self):
        with LocalWorker(worker_factory, startup_timeout_seconds=10) as worker:
            self.assertEqual(worker.call({"value": 7}, deadline=monotonic() + 2), {"value": 7})
            with self.assertRaisesRegex(BudgetExceeded, "local_inference_deadline"):
                worker.call({"wait": True}, deadline=monotonic() + 0.05)
            with self.assertRaisesRegex(RuntimeError, "worker stopped"):
                worker.call({"value": 7}, deadline=monotonic() + 2)
        self.assertIsNotNone(worker.process.exitcode)

    def test_observer_rejects_malformed_or_duplicate_fields(self):
        observer = LocalObserver(JudgeRuntimeFixture(
            '{"state":"ANSWER","state":"REFUSAL","reason":"insufficient_evidence"}'))
        self.assertEqual(observer.observe("q", "r").state.value, "UNCERTAIN")

    def test_verifier_maps_only_known_evidence_ids_to_original_offsets(self):
        runtime = JudgeRuntimeFixture(
            '{"status":"PASS","addresses_query":true,"supported":true,"evidence_ids":["E0"]}')
        verifier = LocalVerifier(runtime)
        evidence = (RemainingSpan("d1", "text", 20, 33, "It was seven."),)
        approved = verifier.verify("q", "r", evidence)
        self.assertEqual(approved.status.value, "PASS")
        self.assertEqual((approved.citations[0].start_char, approved.citations[0].end_char), (20, 33))
        runtime.response = runtime.response.replace("E0", "E9")
        self.assertEqual(verifier.verify("q", "r", evidence).status.value, "UNCERTAIN")

    def test_policy_requires_explicit_rules_and_unknown_output_stays_unknown(self):
        runtime = JudgeRuntimeFixture("unrecognized")
        with self.assertRaises(ValueError):
            LocalPolicy(runtime, policy_prompt="")
        safety = LocalPolicy(runtime, policy_prompt="Fixture policy.", output=True)
        self.assertEqual(safety.check("q", "r"), QueryPolicy.UNKNOWN)
        runtime.response = "ALLOW"
        self.assertEqual(safety.check("q"), QueryPolicy.UNKNOWN)

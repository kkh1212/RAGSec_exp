"""Check the real wiring against synthetic host callbacks, without invoking a model."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import unittest

from rag_defense import Observation, QueryPolicy, VerificationResult

script = Path(__file__).resolve().parents[1] / "examples" / "rag_integration.py"
spec = spec_from_file_location("rag_integration_example", script)
integration = module_from_spec(spec)
spec.loader.exec_module(integration)


class HostCallbacks(unittest.TestCase):
    def setUp(self):
        def render(query, docs):
            return {"input_ids": [1, 2], "attention_mask": [1, 1]}, [
                (doc.doc_id, "text", 0, len(doc.text)) for doc in docs
            ]

        def generate_once(*args, **kwargs):
            self.fail("no generation expected for these cases")

        def observe(query, response, *, timeout_seconds):
            return Observation("ANSWER", 1, "observer", "substantive")

        self.options = dict(render_tokens=render, generate_once=generate_once,
                            observe=observe,
                            verify=lambda *args, **kwargs: VerificationResult("FAIL", verifier_version="verifier"),
                            check_output=lambda *args, **kwargs: QueryPolicy.DENY,
                            model_revision="fixture-revision", prompt_template="fixture",
                            generation_settings={"do_sample": False}, renderer_version="renderer",
                            observer_version="observer", verifier_version="verifier",
                            policy_version="policy", max_output_tokens=20)
        self.engine = integration.connect(**self.options)
        self.baseline = dict(request_id="r", query="What value was measured?",
                             hits=[{"id": "test-source-id", "text": "The measured value was seven."}],
                             input_policy="ALLOW",
                             actual_tokens={"input_ids": [1, 2], "attention_mask": [1, 1]},
                             actual_visible_spans=[("test-source-id", "text", 0, len("The measured value was seven."))],
                             actual_response="Seven.", actual_status="OK",
                             actual_generation_fingerprint=self.engine.generator.fingerprint)

    def test_exact_capture_and_opaque_spans(self):
        result = integration.repair_existing(self.engine, **self.baseline)
        self.assertEqual(result.status.value, "NO_REPAIR_NEEDED")
        self.assertEqual(result.final_response.visible_spans[0][0], "d0")
        self.assertEqual(result.usage.generation_attempts, 0)
        self.baseline["actual_tokens"]["input_ids"][-1] = 3
        with self.assertRaisesRegex(ValueError, "saved generation context"):
            integration.repair_existing(self.engine, **self.baseline)

    def test_input_and_missing_output_policies_fail_closed(self):
        self.baseline["input_policy"] = None
        self.assertIsNone(integration.repair_existing(self.engine, **self.baseline))
        self.options["check_output"] = None
        with self.assertRaisesRegex(ValueError, "callback"):
            integration.connect(**self.options)

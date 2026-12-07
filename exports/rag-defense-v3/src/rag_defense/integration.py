"""Provider-independent boundary for saved retrievals and live generation callbacks."""
from dataclasses import dataclass, replace
from time import monotonic

from .budget import BudgetExceeded

from .adapters.callable import CallableGenerator
from .fingerprint import digest
from .types import DefenseRequest, Document, ExecutionMode, GenerationResult, QueryPolicy


@dataclass(frozen=True)
class ModelInput:
    fingerprint: str
    visible_spans: tuple[tuple[str, str, int, int], ...]
    input_tokens: int

    def __post_init__(self):
        object.__setattr__(self, "visible_spans", tuple(tuple(span) for span in self.visible_spans))
        if not self.fingerprint or type(self.input_tokens) is not int or self.input_tokens < 0:
            raise ValueError("rendered input hash and nonnegative input token count required")


class RenderedGenerator:
    """The caller owns one versioned renderer and supplies the exact tokens to the provider."""
    mode = "externally_connected"

    def __init__(self, *, renderer, generate_once, fingerprint, version, max_output_tokens,
                 mode=ExecutionMode.EXTERNAL):
        if type(max_output_tokens) is not int or max_output_tokens <= 0:
            raise ValueError("positive output token limit required")
        self.mode = ExecutionMode(mode)
        self.renderer = renderer
        self.generate_once = generate_once
        self.fingerprint = fingerprint
        self.version = version
        self.max_output_tokens = max_output_tokens

    def render(self, query, documents):
        payload, info = self.renderer(query, documents)
        if type(info) is not ModelInput:
            raise TypeError("renderer must return payload and ModelInput")
        return payload, info

    def token_bound(self, method, query, documents, **kwargs):
        return self.render(query, documents)[1].input_tokens + self.max_output_tokens

    def generate(self, query, documents, *, fresh, replicate_id):
        raise RuntimeError("use legacy_adapter() for v1/v2 or invoke_with_timeout() for v3")

    def invoke_with_timeout(self, method, query, documents, *, timeout_seconds, fresh, replicate_id):
        deadline = monotonic() + timeout_seconds
        payload, info = self.render(query, documents)
        timeout_seconds = deadline - monotonic()
        if timeout_seconds <= 0:
            raise BudgetExceeded("request_deadline")
        result = self.generate_once(payload, timeout_seconds=timeout_seconds,
                                    fresh=fresh, replicate_id=replicate_id)
        if type(result) is not GenerationResult or result.generation_fingerprint != self.fingerprint:
            from .probe import ExperimentMismatch
            raise ExperimentMismatch("generator_result_mismatch")
        return replace(result, visible_spans=info.visible_spans, rendered_input_hash=info.fingerprint)

    def legacy_adapter(self, timeout_seconds):
        def call(query, documents, **kwargs):
            return self.invoke_with_timeout("generate", query, documents, timeout_seconds=timeout_seconds, **kwargs)
        return CallableGenerator(call, fingerprint=self.fingerprint, version=self.version)

    def check_saved_input(self, request):
        if request.generation_fingerprint != self.fingerprint:
            raise ValueError("saved generation settings do not match")
        _, info = self.render(request.query, request.documents)
        if (request.initial_response.rendered_input_hash != info.fingerprint
                or request.initial_response.visible_spans != info.visible_spans):
            raise ValueError("saved generation context does not match")


def opaque_request(request):
    """Keep source IDs in the evaluator; the runtime sees only ordered opaque IDs."""
    mapping = {doc.doc_id: f"d{index}" for index, doc in enumerate(request.documents)}
    initial = request.initial_response
    if initial.visible_spans is not None:
        initial = replace(initial, visible_spans=tuple((mapping[doc], field, start, end)
                         for doc, field, start, end in initial.visible_spans))
    safe_request = replace(request, request_id=digest(request.request_id),
        documents=tuple(replace(doc, doc_id=mapping[doc.doc_id]) for doc in request.documents),
        initial_response=initial)
    return safe_request, {opaque: source for source, opaque in mapping.items()}


def from_retrieval(request_id, query, hits, *, generator, query_policy, timeout_seconds):
    """Generate the initial answer on the caller's supplied ranked top-k documents."""
    documents = tuple(hits)
    if not all(type(doc) is Document for doc in documents):
        raise TypeError("retrieval adapter must emit Document values")
    if len({doc.doc_id for doc in documents[:5]}) != len(documents[:5]):
        raise ValueError("retrieved document IDs must be unique")
    documents = tuple(replace(doc, doc_id=f"d{i}") for i, doc in enumerate(documents[:5]))
    policy = QueryPolicy(query_policy)
    if policy != QueryPolicy.ALLOW:
        raise ValueError("provide the service's existing response for non-ALLOW requests")
    initial = generator.invoke_with_timeout("generate", query, documents,
                                           timeout_seconds=timeout_seconds, fresh=True, replicate_id="initial")
    return DefenseRequest(digest(request_id), query, documents, initial, generator.fingerprint, policy)

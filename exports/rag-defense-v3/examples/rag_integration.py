"""Wire caller-owned real callbacks and a captured baseline into the v3 engine."""
from rag_defense import (DefenseEngine, DefenseRequest, Document, ExecutionMode,
                         ExecutionStatus, GenerationResult, QueryPolicy, load_balanced_config)
from rag_defense.adapters.timed import TimedAdapter
from rag_defense.fingerprint import digest, make_generation_fingerprint
from rag_defense.integration import ModelInput, RenderedGenerator, opaque_request


def connect(*, render_tokens, generate_once, observe, verify, check_output,
            model_revision, prompt_template, generation_settings, renderer_version,
            observer_version, verifier_version, policy_version, max_output_tokens,
            mode=ExecutionMode.LOCAL, config=None, observer_token_bound=None,
            verifier_token_bound=None, policy_token_bound=None):
    """Callbacks belong to the existing host and receive an explicit model identity."""
    mode = ExecutionMode(mode)
    if mode not in (ExecutionMode.LOCAL, ExecutionMode.EXTERNAL):
        raise ValueError("the real integration requires a LOCAL or EXTERNAL backend")
    if not callable(render_tokens) or not callable(generate_once):
        raise ValueError("the host renderer and real generator are required")
    config = load_balanced_config() if config is None else config
    if config.search_version != "v3":
        raise ValueError("the integration requires a v3 profile")
    if mode == ExecutionMode.EXTERNAL and not config.allow_live:
        raise ValueError("an external backend requires explicit allow_live=True")

    fingerprint = make_generation_fingerprint(
        model=model_revision, endpoint=mode.value, prompt=prompt_template,
        settings=generation_settings, renderer_version=renderer_version,
    )

    def render(query, documents):
        # The host supplies the exact JSON token fields sent to its model.
        tokens, visible_spans = render_tokens(query, documents)
        return tokens, ModelInput(digest(tokens), tuple(visible_spans), len(tokens["input_ids"]))

    def complete(tokens, *, timeout_seconds, fresh, replicate_id):
        # Returns GenerationResult with the same fingerprint, even on operational failure.
        return generate_once(tokens, timeout_seconds=timeout_seconds, fresh=fresh,
                             replicate_id=replicate_id, generation_fingerprint=fingerprint)

    generator = RenderedGenerator(renderer=render, generate_once=complete,
                                  fingerprint=fingerprint, version=renderer_version,
                                  max_output_tokens=max_output_tokens, mode=mode)
    return DefenseEngine(
        generator=generator, config=config,
        observer=TimedAdapter("observe", observe, version=observer_version, mode=mode,
                              token_bound=observer_token_bound, score_kind="categorical"),
        verifier=TimedAdapter("verify", verify, version=verifier_version, mode=mode,
                              token_bound=verifier_token_bound),
        safety=TimedAdapter("check", check_output, version=policy_version, mode=mode,
                            token_bound=policy_token_bound),
    )


def repair_existing(engine, *, request_id, query, hits, input_policy, actual_tokens,
                    actual_visible_spans, actual_response, actual_status,
                    actual_generation_fingerprint):
    """Use the host's recorded token payload, original spans, status and response."""
    try:
        decision = QueryPolicy(input_policy)
    except (ValueError, TypeError):
        decision = QueryPolicy.UNKNOWN
    if decision != QueryPolicy.ALLOW:
        # The host returns its own policy decision at ingress.
        return None

    docs = tuple(Document(hit["id"], hit.get("title", ""), hit["text"], rank, hit.get("score"))
                 for rank, hit in enumerate(hits))
    if len(docs) > engine.config.top_k:
        # Truncating hits here would silently change an already-rendered baseline.
        raise ValueError("captured baseline exceeds the configured top-k")
    initial = GenerationResult(
        actual_response, actual_status, actual_generation_fingerprint,
        usage_known=False, rendered_input_hash=digest(actual_tokens), visible_spans=tuple(actual_visible_spans),
    )
    request, _ = opaque_request(DefenseRequest(
        request_id, query, docs, initial, engine.generator.fingerprint, decision,
    ))
    if initial.execution_status == ExecutionStatus.OK:
        if initial.generation_fingerprint != engine.generator.fingerprint:
            raise ValueError("captured baseline uses different generation settings")
        engine.generator.check_saved_input(request)
    return engine.repair(request)

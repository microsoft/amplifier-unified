from acp.schema import Usage

from amplifier_web.acp_usage import context_usage, prompt_usage, response_usage


def test_prompt_usage_preserves_unknown_counts():
    first = {"inputTokens": 10, "outputTokens": 2, "totalTokens": 12, "cacheReadTokens": 3}
    second = {"inputTokens": 20, "outputTokens": 4, "totalTokens": 24, "cacheReadTokens": 0}
    assert response_usage(prompt_usage([first, second])) == {
        "inputTokens": 30, "outputTokens": 6, "totalTokens": 36, "cachedReadTokens": 3,
    }
    assert prompt_usage([first, {"inputTokens": 5}]) is None


def test_usage_projections_exclude_metadata():
    assert response_usage(Usage(
        input_tokens=1, output_tokens=0, total_tokens=1, field_meta={"private": "sentinel"},
    )) == {"inputTokens": 1, "outputTokens": 0, "totalTokens": 1}
    assert context_usage({
        "used": 20, "size": 100,
        "cost": {"amount": 0, "currency": "USD", "_meta": {"private": "sentinel"}},
        "_meta": {"private": "sentinel"},
    }) == {"used": 20, "size": 100, "cost": {"amount": 0, "currency": "USD"}}
    assert context_usage({"used": 20, "size": 100}) == {"used": 20, "size": 100}
    assert context_usage({"used": 20}) is None


def test_usage_update_uses_one_measured_call_and_exact_model_capacity():
    from amplifier_web.acp_usage import usage_update

    event = {"label": "Model call", "phase": "completed", "modelWindowTokens": 200,
             "usage": {"inputTokens": 20, "outputTokens": 4, "grossTotalTokens": 25}}
    assert usage_update(event, .012).model_dump(by_alias=True, exclude_none=True) == {
        "sessionUpdate": "usage_update", "used": 25, "size": 200,
        "cost": {"amount": .012, "currency": "USD"},
    }
    assert usage_update(event, None).cost is None
    assert usage_update({**event, "modelWindowTokens": None}, .012) is None
    assert usage_update({**event, "usage": {"grossTotalTokens": 25}}, .012) is None


def test_runtime_preserves_capacity_only_for_the_foreground_session():
    from amplifier_web.runtime import normalize_event

    call = {"kind": "llm", "sessionId": "root", "rootSessionId": "root",
            "phase": "completed", "modelWindowTokens": 200}
    assert normalize_event({"type": "execution.event", "event": call}, "root")[1]["modelWindowTokens"] == 200
    assert "modelWindowTokens" not in normalize_event(
        {"type": "execution.event", "event": {**call, "sessionId": "child"}}, "root",
    )[1]

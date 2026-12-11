"""Unit coverage for the bounded generation-repair loop (spec #958 D3)."""

from __future__ import annotations

import json

import httpx
import pytest


def _output(payload, *, meta=None):
    from semantica_dataagent.knowledge_synthesizer import LLMJsonResult

    return LLMJsonResult(payload, meta=meta)


def test_repair_loop_converges_on_first_attempt():
    from semantica_dataagent import generation_repair

    prompts = []

    def generate(errors):
        prompts.append(errors)
        return _output({"ok": 1}, meta={"input_tokens": 3, "output_tokens": 2})

    outcome = generation_repair.run_repair_loop(generate, lambda output: [])

    assert prompts == [None]
    assert outcome.converged is True
    assert outcome.repairs == 0
    assert outcome.errors == []
    assert outcome.usage == {"input_tokens": 3, "output_tokens": 2}


def test_repair_loop_converges_after_one_repair():
    from semantica_dataagent import generation_repair

    error = {"path": "proposals[0].concepts.orders.name", "rule": "min_length"}
    prompts = []

    def generate(errors):
        prompts.append(errors)
        return _output({"attempt": len(prompts)})

    def validate(output):
        return [error] if output["attempt"] == 1 else []

    outcome = generation_repair.run_repair_loop(generate, validate)

    assert prompts == [None, [error]]
    assert outcome.converged is True
    assert outcome.repairs == 1
    assert outcome.output["attempt"] == 2


def test_repair_loop_converges_after_two_repairs():
    from semantica_dataagent import generation_repair

    error = {"path": "proposals[0].rule", "rule": "enum"}
    prompts = []

    def generate(errors):
        prompts.append(errors)
        return _output({"attempt": len(prompts)})

    def validate(output):
        return [error] if output["attempt"] < 3 else []

    outcome = generation_repair.run_repair_loop(generate, validate)

    assert [None, [error], [error]] == prompts
    assert outcome.converged is True
    assert outcome.repairs == 2
    assert outcome.output["attempt"] == 3


def test_repair_loop_rejects_after_two_fruitless_repairs():
    from semantica_dataagent import generation_repair

    error = {"path": "proposals[0].concepts.orders.description", "rule": "min_length"}
    prompts = []

    def generate(errors):
        prompts.append(errors)
        return _output({"attempt": len(prompts)})

    outcome = generation_repair.run_repair_loop(generate, lambda output: [error])

    assert prompts == [None, [error], [error]]
    assert outcome.converged is False
    assert outcome.repairs == 2
    assert outcome.errors == [error]


def test_repair_loop_reports_generation_failure_without_output():
    from semantica_dataagent import generation_repair

    outcome = generation_repair.run_repair_loop(lambda errors: None, lambda _: [])

    assert outcome.converged is False
    assert outcome.output is None
    assert outcome.errors[0]["rule"] == "generation_failed"


def test_group_proposal_errors_splits_entries_and_globals():
    from semantica_dataagent import generation_repair

    errors = [
        {"path": "proposals[0].concepts.orders.name", "rule": "min_length"},
        {"path": "proposals[2].metrics.revenue.expression", "rule": "enum"},
        {"path": "concepts.orders.origin", "rule": "required"},
    ]

    grouped, has_global = generation_repair.group_proposal_errors(errors)
    indices, global_flag = generation_repair.invalid_proposal_indices(errors)

    assert set(grouped) == {0, 2}
    assert len(grouped[0]) == 1
    assert has_global is True
    assert indices == {0, 2}
    assert global_flag is True


def _openai_provider():
    return {
        "type": "openai-completions",
        "base_url": "https://provider.example",
        "model": "gpt-test",
    }


def _openai_response(content, *, usage=None, status=200):
    body = {"choices": [{"message": {"content": json.dumps(content)}}]}
    if usage is not None:
        body["usage"] = usage
    return httpx.Response(
        status,
        request=httpx.Request("POST", "https://provider.example"),
        json=body,
    )


def test_invoke_llm_json_sends_json_schema_temperature_and_reports_tokens(monkeypatch):
    from semantica_dataagent import knowledge_synthesizer

    bodies = []

    def fake_post(url, *, json, **_kwargs):
        bodies.append(json)
        return _openai_response(
            {"proposals": []},
            usage={"prompt_tokens": 31, "completion_tokens": 7},
        )

    monkeypatch.setattr(knowledge_synthesizer.httpx, "post", fake_post)
    schema = {"type": "object", "properties": {"proposals": {"type": "array"}}}

    result = knowledge_synthesizer.invoke_llm_json(
        _openai_provider(), "system", {"q": 1}, response_schema=schema
    )

    assert result == {"proposals": []}
    sent = bodies[0]
    assert sent["temperature"] == 0
    assert sent["response_format"]["type"] == "json_schema"
    assert sent["response_format"]["json_schema"]["schema"] == schema
    assert result.meta == {
        "input_tokens": 31,
        "output_tokens": 7,
        "response_format": "json_schema",
        "provider_type": "openai-completions",
        "model": "gpt-test",
        "temperature": 0.0,
    }


def test_invoke_llm_json_falls_back_to_prompt_schema_on_4xx(monkeypatch):
    from semantica_dataagent import knowledge_synthesizer

    bodies = []

    def fake_post(url, *, json, **_kwargs):
        bodies.append(json)
        if len(bodies) == 1:
            return httpx.Response(
                400,
                request=httpx.Request("POST", url),
                json={"error": "response_format unsupported"},
            )
        return _openai_response(
            {"proposals": []},
            usage={"prompt_tokens": 10, "completion_tokens": 2},
        )

    monkeypatch.setattr(knowledge_synthesizer.httpx, "post", fake_post)
    schema = {"type": "object"}

    result = knowledge_synthesizer.invoke_llm_json(
        _openai_provider(), "system", {}, response_schema=schema
    )

    assert len(bodies) == 2
    assert "response_format" in bodies[0]
    assert "response_format" not in bodies[1]
    # The schema stays in the prompt so the server-side validator can still gate.
    assert "JSON Schema" in bodies[1]["messages"][0]["content"]
    assert result.meta["response_format"] == "prompt"
    assert (result.meta["input_tokens"], result.meta["output_tokens"]) == (10, 2)


def test_invoke_llm_json_omits_unknown_usage_fields(monkeypatch):
    from semantica_dataagent import knowledge_synthesizer

    monkeypatch.setattr(
        knowledge_synthesizer.httpx,
        "post",
        lambda url, **_kwargs: _openai_response({"proposals": []}),
    )

    result = knowledge_synthesizer.invoke_llm_json(_openai_provider(), "system", {})

    assert result.meta["input_tokens"] is None
    assert result.meta["output_tokens"] is None
    assert result.meta["response_format"] == "prompt"


def _session_chunk():
    return {
        "document_ref": "document:metrics/orders.md",
        "section_ref": "document:metrics/orders.md#section-2",
        "chunk_ref": "document:metrics/orders.md#chunk-2",
        "chunk_sha256": "sha",
        "section": "订单数",
        "content": "订单数按订单编号去重统计。",
    }


def _create_item(target, patch):
    return {
        "chunk_index": 0,
        "action": "create",
        "doc_ref": "document:metrics/orders.md",
        "section_ref": "document:metrics/orders.md#section-2",
        "statement": "订单数按订单编号去重统计。",
        "structured_patch": {"version": 1, **patch},
    }


def _reconciliation():
    from semantica_dataagent.discovery_doc_source import _Reconciliation

    return _Reconciliation(
        graph=object(),
        project_id="default",
        generation="gen",
        event_id="run",
        source_type="markdown_upload",
        observe_only=True,
    )


@pytest.mark.parametrize(
    ("target", "patch"),
    [
        ("concept:orders", {"concepts": {"orders": {"name": "订单"}}}),
        (
            "metric:order_count",
            {"metrics": {"order_count": {"name": "订单数", "expression": "COUNT(1)"}}},
        ),
    ],
)
def test_session_known_set_dedups_create_target_across_batches(target, patch):
    reconciliation = _reconciliation()
    draft = reconciliation.process(
        _create_item(target, patch),
        [_session_chunk()],
        existing={},
        concepts=set(),
        session_created={target},
    )

    assert draft.decision == "deduplicated"
    assert draft.reason.startswith("session_duplicate")
    assert draft.target == target


def test_session_known_set_lets_unseen_target_through(monkeypatch):
    from semantica_dataagent import discovery_doc_source

    monkeypatch.setattr(discovery_doc_source.knowledge, "execute", lambda *a, **k: [])
    monkeypatch.setattr(
        discovery_doc_source.discovery_plans, "ensure_plan", lambda *a, **k: None
    )
    marker = discovery_doc_source.DocumentDraft(
        "concept", "concept:orders", {}, "proposed"
    )
    calls = []

    def submit(**kwargs):
        calls.append(kwargs)
        return marker

    monkeypatch.setattr(discovery_doc_source, "_submit_draft", submit)
    reconciliation = discovery_doc_source._Reconciliation(
        graph=object(),
        project_id="default",
        generation="gen",
        event_id="run",
        source_type="markdown_upload",
        observe_only=False,
    )

    draft = reconciliation.process(
        _create_item("concept:orders", {"concepts": {"orders": {"name": "订单"}}}),
        [_session_chunk()],
        existing={},
        concepts=set(),
        session_created={"concept:customers"},
    )

    assert draft is marker
    assert calls and calls[0]["slug"] == "orders"

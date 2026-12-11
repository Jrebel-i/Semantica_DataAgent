"""Deterministic gates for structured document candidates (spec #958 D5/D6)."""

import json
import re

import pytest
from semantica_dataagent import gates


@pytest.mark.parametrize(
    ("source", "quote", "passed"),
    [
        # Verbatim hit.
        ("按已支付订单计数", "按已支付订单计数", True),
        # Newline differences fold to a single space.
        ("第一行\n第二行", "第一行 第二行", True),
        # Full-width punctuation normalizes to half-width.
        ("订单（已支付）", "订单(已支付)", True),
        # Runs of whitespace collapse.
        ("订单  总数", "订单 总数", True),
        # A paraphrased "gist" is not an anchor hit.
        ("按已支付订单计数", "按已付款订单统计", False),
        # A missing quote cannot satisfy the gate.
        ("按已支付订单计数", "", False),
    ],
)
def test_anchor_gate_tolerates_formatting_but_not_rewrites(source, quote, passed):
    assert gates.anchor_gate(source, quote)["passed"] is passed


@pytest.mark.parametrize(
    ("source", "description", "passed"),
    [
        ("阈值 30 天，比例 80%", "阈值 30 天，比例 80%", True),
        # A rewritten number is rejected.
        ("阈值 30 天", "阈值 31 天", False),
        # Same value, changed unit is rejected.
        ("阈值 30 天", "阈值 30 小时", False),
        ("近 30 天", "近 30 天", True),
        ("比例百分之 80", "比例 80%", True),
    ],
)
def test_numeric_gate_matches_values_and_units(source, description, passed):
    gate = gates.numeric_gate(source, "concept", "x", {"description": description})
    assert gate["passed"] is passed
    if not passed:
        assert gate["details"][0]["reason"] == "numeric_mismatch"


def test_numeric_gate_ignores_identifiers_and_names():
    # The metric name may contain digits that are not business assertions.
    assert gates.numeric_gate(
        "按订单编号去重统计已创建订单",
        "metric",
        "top10_orders",
        {"expression": "COUNT(DISTINCT order_id)", "name": "Top10 订单数"},
    )["passed"]


@pytest.mark.parametrize("programmatic", [False, True])
def test_source_gate_exemption_depends_on_candidate_origin(programmatic):
    result = gates.source_gates(
        "阈值 30 天",
        None,
        "metric",
        "orders",
        {"description": "阈值 31 天"},
        programmatic=programmatic,
    )
    for gate in result.values():
        assert gate["passed"] is programmatic
        assert (gate.get("status") == "exempt") is programmatic


def test_reference_gate_requires_concept_table_and_physical_schema():
    entry = {"concept_ref": "orders", "table": "shop.orders"}
    assert gates.reference_gate("metric", "m", entry, {"orders"}, True)["passed"]

    missing = gates.reference_gate("metric", "m", entry, set(), True)
    assert missing["passed"] is False
    assert {detail["reason"] for detail in missing["details"]} == {
        "reference_missing_concept"
    }

    no_table = gates.reference_gate(
        "metric", "m", {"concept_ref": "orders"}, {"orders"}, True
    )
    assert {detail["reason"] for detail in no_table["details"]} == {
        "reference_missing_table"
    }

    no_schema = gates.reference_gate("metric", "m", entry, {"orders"}, False)
    assert any(
        detail["reason"] == "requires_physical_schema"
        for detail in no_schema["details"]
    )

    # Concepts carry no physical reference requirement.
    assert gates.reference_gate("concept", "c", {"name": "x"}, set(), False)["passed"]


def test_change_gate_delays_expression_changes_and_deprecation():
    before = {"expression": "COUNT(*)", "table": "shop.orders", "dialect": "doris"}
    changed = {**before, "expression": "COUNT(DISTINCT id)"}
    gate = gates.change_gate("metric", "m", changed, before, "update")
    assert gate["passed"] is True
    assert gate["delayed"] is True
    assert any(
        detail["reason"] == "downstream_dependency" for detail in gate["details"]
    )

    # A one-field description edit is not high-impact.
    edited = {**before, "description": "订单总数"}
    assert (
        gates.change_gate("metric", "m", edited, before, "update")["delayed"] is False
    )

    deprecated = gates.change_gate(
        "metric", "m", {**before, "deprecated": True}, before, "deprecate"
    )
    assert deprecated["delayed"] is True

    # Pure additions are not throttled by field count; the hard gates cover them.
    new_metric = {
        "name": "订单数",
        "expression": "COUNT(*)",
        "table": "shop.orders",
        "dialect": "doris",
        "concept_ref": "orders",
    }
    assert (
        gates.change_gate("metric", "m", new_metric, None, "create")["delayed"] is False
    )


def test_change_gate_delays_oversized_updates():
    before = {
        "name": "订单数",
        "expression": "COUNT(*)",
        "table": "shop.orders",
        "dialect": "doris",
        "concept_ref": "orders",
        "description": "订单总数",
    }
    after = {
        **before,
        "name": "订单总数",
        "expression": "COUNT(DISTINCT id)",
        "table": "shop.orders_v2",
        "description": "全部订单总数",
    }
    gate = gates.change_gate("metric", "m", after, before, "update")
    assert gate["delayed"] is True
    assert any(detail["reason"] == "diff_threshold" for detail in gate["details"])


def test_report_contains_all_hard_gates_and_pending_fidelity():
    hard = {
        "structure": gates.structure_gate(True),
        "anchor": gates.anchor_gate("原文", "原文"),
        "reference": gates.reference_gate("concept", "c", {"name": "x"}, set(), False),
        "numeric": gates.numeric_gate("原文", "concept", "c", {"description": "原文"}),
    }
    change = gates.change_gate("concept", "c", {}, None, "create")
    report = gates.report(hard, change)
    assert set(gates.HARD_GATES) <= set(report)
    assert report["change"]["passed"] is True
    assert report["fidelity"] == {"status": "pending", "tickets": []}
    assert gates.hard_gates_passed(report) is True
    assert gates.failing_details(report) == []


def test_hard_gates_passed_is_false_when_any_gate_is_missing():
    assert gates.hard_gates_passed(None) is False
    assert gates.hard_gates_passed({"structure": gates.structure_gate(True)}) is False


def _verifier_cfg(model="glm-5.3-flash#claude", provider_id="verifier"):
    return {
        "id": provider_id,
        "name": provider_id,
        "model": model,
        "base_url": "http://verifier.invalid",
        "type": "openai-completions",
        "api_key": "",
    }


def _fake_tickets(monkeypatch, outputs):
    from semantica_dataagent import knowledge_synthesizer

    calls = []

    def invoke(provider, prompt, payload, **kwargs):
        calls.append({"provider": provider, "prompt": prompt, "payload": payload})
        index = len(calls) - 1
        return outputs[index] if index < len(outputs) else None

    monkeypatch.setattr(knowledge_synthesizer, "invoke_llm_json", invoke)
    return calls


def test_fidelity_three_tickets_pass_with_evidence_and_delabelled_payload(monkeypatch):
    from semantica_dataagent import fidelity_gate

    calls = _fake_tickets(
        monkeypatch,
        [
            {
                "verdict": "pass",
                "evidence": "原文锚点：Revenue is the total paid amount.",
            },
            {"verdict": "pass", "evidence": [{"field": "name", "basis": "Revenue"}]},
            {"verdict": "pass", "evidence": "还原句与原文句在“已支付总额”处对齐"},
        ],
    )
    context = fidelity_gate.FidelityContext(
        provider=_verifier_cfg(),
        generator={"id": "generator", "model": "deepseek-v4.1-flash-0.4#claude"},
    )

    report = fidelity_gate.check(
        context,
        entry={"name": "收入", "description": "已支付总额"},
        source_quote="Revenue is the total paid amount.",
        source_context="Revenue is the total paid amount. Refunds are excluded.",
    )

    assert report["status"] == "passed"
    assert [ticket["ticket"] for ticket in report["tickets"]] == list(
        fidelity_gate.TICKETS
    )
    for ticket in report["tickets"]:
        assert ticket["verdict"] == "pass"
        assert ticket["evidence"]
        assert ticket["model"] == "glm-5.3-flash#claude"
        assert ticket["prompt_version"].startswith("fidelity-")
    assert len(calls) == 3
    assert len({call["prompt"] for call in calls}) == 3
    for call in calls:
        assert call["provider"]["id"] == "verifier"
        assert set(call["payload"]) == {"entry", "source_quote", "source_context"}
        serialized = json.dumps(call["payload"], ensure_ascii=False)
        for forbidden in ("action", "reason", "difference"):
            assert f'"{forbidden}"' not in serialized


def test_fidelity_any_ticket_failure_blocks(monkeypatch):
    from semantica_dataagent import fidelity_gate

    _fake_tickets(
        monkeypatch,
        [
            {"verdict": "fail", "evidence": ""},
            {"verdict": "pass", "evidence": "字段均可回溯"},
            {"verdict": "pass", "evidence": "两句等价"},
        ],
    )
    context = fidelity_gate.FidelityContext(provider=_verifier_cfg())

    report = fidelity_gate.check(
        context,
        entry={"description": "原文没有的断言"},
        source_quote="原文",
        source_context="原文",
    )

    assert report["status"] == "failed"
    assert [ticket["verdict"] for ticket in report["tickets"]] == [
        "fail",
        "pass",
        "pass",
    ]


def test_fidelity_pass_without_evidence_becomes_failure(monkeypatch):
    from semantica_dataagent import fidelity_gate

    _fake_tickets(
        monkeypatch,
        [
            {"verdict": "pass", "evidence": ""},
            {"verdict": "pass", "evidence": "有依据"},
            {"verdict": "pass", "evidence": "对齐"},
        ],
    )
    context = fidelity_gate.FidelityContext(provider=_verifier_cfg())

    report = fidelity_gate.check(
        context,
        entry={"name": "收入"},
        source_quote="原文",
        source_context="原文",
    )

    first = report["tickets"][0]
    assert report["status"] == "failed"
    assert first["verdict"] == "fail"
    assert first["error"] == "missing_evidence"
    assert first["evidence"] == ""


def test_fidelity_unknown_verdict_and_no_result_are_not_passes(monkeypatch):
    from semantica_dataagent import fidelity_gate

    _fake_tickets(monkeypatch, [{"verdict": "maybe", "evidence": "x"}, None, None])
    context = fidelity_gate.FidelityContext(provider=_verifier_cfg())

    report = fidelity_gate.check(
        context,
        entry={"name": "收入"},
        source_quote="原文",
        source_context="原文",
    )

    assert report["status"] == "failed"
    assert report["tickets"][0]["error"] == "invalid_verdict"
    assert report["tickets"][1]["error"] == "no_result"


def test_fidelity_provider_independence_and_skipped_report(monkeypatch):
    from semantica_dataagent import fidelity_gate, knowledge_synthesizer

    monkeypatch.setattr(
        knowledge_synthesizer,
        "resolve_llm_provider",
        lambda *args, **kwargs: _verifier_cfg(),
    )
    same_provider = fidelity_gate.resolve_context(
        "default",
        generator={"id": "verifier", "model": "deepseek"},
        config={"provider_id": "verifier", "model": "glm-5.3-flash#claude"},
    )
    assert same_provider.enabled is False
    assert same_provider.skip_reason == "provider_not_independent"

    same_model = fidelity_gate.resolve_context(
        "default",
        generator={"id": "generator", "model": "glm-5.3-flash#claude"},
        config={"provider_id": "verifier", "model": "glm-5.3-flash#claude"},
    )
    assert same_model.enabled is False
    assert same_model.skip_reason == "model_not_independent"

    independent = fidelity_gate.resolve_context(
        "default",
        generator={"id": "generator", "model": "deepseek"},
        config={"provider_id": "verifier", "model": "glm-5.3-flash#claude"},
    )
    assert independent.enabled is True
    assert independent.provider["id"] == "verifier"

    unconfigured = fidelity_gate.resolve_context(
        "default",
        generator={"id": "generator", "model": "deepseek"},
        config={"provider_id": None, "model": "glm-5.3-flash#claude"},
    )
    calls = _fake_tickets(monkeypatch, [])
    skipped = fidelity_gate.check(
        unconfigured,
        entry={"name": "收入"},
        source_quote="原文",
        source_context="原文",
    )
    assert skipped == {
        "status": "skipped",
        "reason": "provider_unconfigured",
        "tickets": [],
    }
    assert calls == []


def test_fidelity_skipped_fidelity_is_recorded_in_report(monkeypatch):
    from semantica_dataagent import fidelity_gate

    unconfigured = fidelity_gate.resolve_context(
        "default",
        generator={"id": "generator", "model": "deepseek"},
        config={"provider_id": None, "model": "glm-5.3-flash#claude"},
    )
    fidelity = fidelity_gate.check(
        unconfigured,
        entry={"name": "收入"},
        source_quote="原文",
        source_context="原文",
    )
    hard = {
        "structure": gates.structure_gate(True),
        "anchor": gates.anchor_gate("原文", "原文"),
        "reference": gates.reference_gate("concept", "c", {"name": "x"}, set(), False),
        "numeric": gates.numeric_gate("原文", "concept", "c", {"description": "原文"}),
    }
    report = gates.report(hard, fidelity=fidelity)

    assert report["fidelity"]["status"] == "skipped"
    assert report["fidelity"]["reason"] == "provider_unconfigured"
    assert gates.hard_gates_passed(report) is True


def test_fidelity_requests_are_metered_like_existing_llm_calls(monkeypatch):
    from semantica_dataagent import fidelity_gate, knowledge_synthesizer

    outputs = [
        knowledge_synthesizer.LLMJsonResult(
            {"verdict": "pass", "evidence": "锚点"},
            meta={"input_tokens": 11, "output_tokens": 3},
        )
        for _ in range(3)
    ]
    _fake_tickets(monkeypatch, outputs)
    usage = []
    context = fidelity_gate.FidelityContext(
        provider=_verifier_cfg(), record_usage=usage.append
    )

    fidelity_gate.check(
        context,
        entry={"name": "收入"},
        source_quote="原文",
        source_context="原文",
    )

    assert len(usage) == 3
    assert all(meta == {"input_tokens": 11, "output_tokens": 3} for meta in usage)


def test_fidelity_prompts_do_not_reuse_generation_wording():
    from semantica_dataagent import (
        discovery_doc_source,
        document_reference_agent,
        document_shape,
        fidelity_gate,
    )

    generation_prompts = {
        "extraction": discovery_doc_source._SYSTEM_PROMPT,
        "shape": document_shape.SHAPE_PROMPT,
        "repair": document_reference_agent._PROMPT,
    }
    prompts = list(fidelity_gate.TICKET_PROMPTS.values())
    assert len(set(prompts)) == len(fidelity_gate.TICKETS)

    def cjk(text):
        return "".join(re.findall(r"[\u4e00-\u9fff]+", text))

    for prompt in prompts:
        for generation_prompt in generation_prompts.values():
            assert prompt not in generation_prompt
            assert generation_prompt not in prompt
            forwarded = cjk(prompt)
            generated = cjk(generation_prompt)
            shared = {forwarded[i : i + 6] for i in range(len(forwarded) - 5)} & {
                generated[i : i + 6] for i in range(len(generated) - 5)
            }
            assert shared == set()

import pytest
from semantica_dataagent import document_reference_recall as recall


@pytest.mark.parametrize(
    "text, static, enabled, expected",
    [
        ("参见销售管理办法", [], True, True),
        ("详见规则", [], True, True),
        ("参照规定", [], True, True),
        ("口径见销售办法", [], True, True),
        ("同销售口径", [], True, True),
        ("按销售规定执行", [], True, True),
        ("普通业务说明", [], True, False),
        ("参见销售管理办法", [object()], True, False),
        ("参见销售管理办法", [], False, False),
    ],
)
def test_implicit_trigger(text, static, enabled, expected):
    assert recall.implicit_request([{"content": text}], static, enabled=enabled) == (
        {"reason": "implicit_agent"} if expected else None
    )


def test_agent_tool_roundtrip():
    from semantica_dataagent import document_reference_agent as agent

    seen = []

    def llm(provider, prompt, payload):
        seen.append(payload)
        if len(seen) == 1:
            return {"tool": "list_documents", "args": {}}
        return {
            "done": True,
            "references": [{"doc_ref": "document:a/b.md", "reason": "依据"}],
        }

    result = agent.run(
        [{"content": "参见办法"}],
        None,
        {"list_documents": lambda: ["doc"]},
        max_rounds=3,
        wallclock_seconds=10,
        llm=llm,
    )
    assert result == [{"doc_ref": "document:a/b.md", "reason": "依据"}]
    assert seen[1]["results"][0]["result"] == ["doc"]


def test_agent_round_limit():
    from semantica_dataagent import document_reference_agent as agent

    calls = []

    def llm(*args):
        calls.append(1)
        return {
            "tool": "list_documents",
            "args": {},
            "references": [{"doc_ref": "document:a/b.md", "reason": "依据"}],
        }

    result = agent.run(
        [],
        None,
        {"list_documents": list},
        max_rounds=2,
        wallclock_seconds=10,
        llm=llm,
    )
    assert len(calls) == 2
    assert result == [{"doc_ref": "document:a/b.md", "reason": "依据"}]


def test_agent_wallclock_returns_collected_references():
    import time

    from semantica_dataagent import document_reference_agent as agent

    def llm(*args):
        return {
            "tool": "list_documents",
            "args": {},
            "references": [{"doc_ref": "document:a/b.md", "reason": "依据"}],
        }

    def slow():
        time.sleep(0.2)
        return []

    start = time.monotonic()
    result = agent.run(
        [],
        None,
        {"list_documents": slow},
        max_rounds=5,
        wallclock_seconds=0.02,
        llm=llm,
    )
    assert time.monotonic() - start < 0.15
    assert result == [{"doc_ref": "document:a/b.md", "reason": "依据"}]


def test_agent_settings_limits():
    from semantica_dataagent import project_context

    for key, (default, minimum, maximum) in project_context.AGENT_SETTINGS.items():
        assert project_context.parse_agent_setting(key, None) == default
        assert project_context.parse_agent_setting(key, str(minimum)) == minimum
        assert project_context.parse_agent_setting(key, str(maximum)) == maximum
        for value in (str(minimum - 1), str(maximum + 1), "bad"):
            with pytest.raises(ValueError):
                project_context.parse_agent_setting(key, value)


def test_agent_references_share_recall_budget_and_deduplication():
    chunks = [
        {
            "document_ref": "document:a/source.md",
            "chunk_ref": "chunk:1",
            "content": "参见规则",
        }
    ]
    refs = [
        {"doc_ref": "document:a/one.md", "reason": "依据"},
        {"doc_ref": "document:a/one.md", "reason": "重复"},
        {"doc_ref": "document:a/two.md", "reason": "依据"},
    ]

    def read(ref):
        return {
            "content": "# Title\n内容",
            "sections": [
                {
                    "ref": "section:1",
                    "section_path": ["Title"],
                    "line_start": 1,
                    "line_end": 2,
                }
            ],
        }

    documents, skipped, truncated = recall.recall(
        chunks, read, max_docs=1, max_chars=100, depth=1, additional_references=refs
    )
    assert [doc["doc_ref"] for doc in documents] == ["document:a/one.md"]
    assert skipped == 0 and truncated
    documents, _, truncated = recall.recall(
        chunks, read, max_docs=2, max_chars=1, depth=1, additional_references=refs
    )
    assert documents == [] and truncated


def test_repair_revalidates_and_defers_bad_output():
    from semantica_dataagent import discovery_doc_source as source

    chunk = {
        "document_ref": "document:a",
        "chunk_ref": "c",
        "section_ref": "s",
        "content": "真实引文",
    }
    original = {"action": "defer", "chunk_index": 0}
    calls = []

    class Reconciliation:
        def process(self, item, *args):
            calls.append(item)
            if item.get("source_quote") != "真实引文":
                return source.DocumentDraft(
                    "override", "x", {}, "rejected", "source_quote_not_found"
                )
            return source.DocumentDraft("concept", "concept:x", {}, "proposed")

    deferred = []
    drafts = list(
        source._process_batch(
            {"proposals": [original]},
            [chunk],
            project_id="p",
            run_id="r",
            concepts=set(),
            existing={},
            budget=source._DraftBudget(),
            reconciliation=Reconciliation(),
            incomplete=set(),
            repair=lambda item, chunk, reason: {
                "action": "create",
                "source_quote": "伪造",
            },
            deferred_items=deferred,
        )
    )
    assert len(calls) == 1
    assert calls[0]["source_quote"] == "伪造"
    assert drafts[0].decision == "rejected"
    assert deferred[0]["reason"]["code"] == "source_quote_not_found"


def test_repair_agent_roundtrip_and_timeout():
    from semantica_dataagent import document_reference_agent as agent

    seen = []

    def llm(provider, prompt, payload):
        seen.append(payload)
        if len(seen) == 1:
            return {"tool": "list_documents", "args": {}}
        return {"done": True, "proposal": {"action": "create", "source_quote": "原文"}}

    result = agent.repair(
        {"action": "defer"},
        {"content": "原文"},
        {"code": "defer"},
        None,
        {"list_documents": lambda: ["doc"]},
        max_rounds=2,
        wallclock_seconds=1,
        llm=llm,
    )
    assert result["source_quote"] == "原文"
    assert seen[1]["results"][0]["result"] == ["doc"]
    assert (
        agent.repair(
            {},
            {"content": "原文"},
            {},
            None,
            {},
            max_rounds=0,
            wallclock_seconds=1,
            llm=llm,
        )
        is None
    )


def test_repair_quote_and_location_pass_real_reconciliation(monkeypatch):
    from semantica_dataagent import discovery_doc_source as source

    chunk = {
        "document_ref": "document:a",
        "chunk_ref": "c",
        "chunk_sha256": "hash",
        "section_ref": "s",
        "section": "标题",
        "content": "真实引文",
    }
    reconciler = source._Reconciliation(
        None, "p", "g", "r", "document_discovery", observe_only=True
    )
    monkeypatch.setattr(source._Reconciliation, "definition", lambda self, target: {})
    base = {
        "action": "create",
        "chunk_index": 0,
        "doc_ref": "document:a",
        "section_ref": "s",
        "statement": "真实引文",
        "source_quote": "伪造",
        "structured_patch": {"version": 1, "concepts": {"x": {"name": "X"}}},
    }
    assert reconciler.process(base, [chunk], {}, set()).reason.startswith(
        "source_quote_not_found"
    )
    assert reconciler.process(
        {**base, "source_quote": "真实引文", "section_ref": "wrong"}, [chunk], {}, set()
    ).reason.startswith("evidence_not_locatable")
    assert (
        reconciler.process(
            {**base, "source_quote": "真实引文"}, [chunk], {}, set()
        ).decision
        == "deduplicated"
    )


@pytest.mark.parametrize(
    "trigger", ["defer", "conflict", "source_quote_not_found", "evidence_not_locatable"]
)
def test_repair_once_and_continue_batch(trigger):
    from semantica_dataagent import discovery_doc_source as source

    chunk = {"document_ref": "document:a", "chunk_ref": "c", "content": "原文"}
    original = {
        "action": trigger if trigger in {"defer", "conflict"} else "create",
        "chunk_index": 0,
        "tag": trigger,
    }
    other = {"action": "create", "chunk_index": 0, "tag": "other"}
    calls = []

    class Reconciliation:
        def process(self, item, *args):
            if item["tag"] == trigger:
                return source.DocumentDraft(
                    "override", "x", {}, "rejected", trigger + ": bad"
                )
            return source.DocumentDraft("concept", "concept:x", {}, "proposed")

    def repair(item, part, reason):
        calls.append((item, part, reason))
        return {"action": "create", "tag": "fixed", "source_quote": "原文"}

    deferred = []
    drafts = list(
        source._process_batch(
            {"proposals": [original, other]},
            [chunk],
            project_id="p",
            run_id="r",
            concepts=set(),
            existing={},
            budget=source._DraftBudget(),
            reconciliation=Reconciliation(),
            incomplete=set(),
            repair=repair,
            deferred_items=deferred,
        )
    )
    assert [draft.decision for draft in drafts] == ["proposed", "proposed"]
    assert calls == [(original, chunk, {"code": trigger})]
    assert deferred == []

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
        {"list_documents": lambda: []},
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

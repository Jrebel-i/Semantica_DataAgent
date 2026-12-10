import pytest

from semantica_dataagent import document_reference_recall as recall


@pytest.mark.parametrize("text, static, enabled, expected", [
    ("参见销售管理办法", [], True, True),
    ("详见规则", [], True, True),
    ("参照规定", [], True, True),
    ("口径见销售办法", [], True, True),
    ("同销售口径", [], True, True),
    ("按销售规定执行", [], True, True),
    ("普通业务说明", [], True, False),
    ("参见销售管理办法", [object()], True, False),
    ("参见销售管理办法", [], False, False),
])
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
        return {"done": True, "references": [{"doc_ref": "document:a/b.md", "reason": "依据"}]}
    result = agent.run([{"content": "参见办法"}], None, {"list_documents": lambda: ["doc"]}, max_rounds=3, wallclock_seconds=10, llm=llm)
    assert result == [{"doc_ref": "document:a/b.md", "reason": "依据"}]
    assert seen[1]["results"][0]["result"] == ["doc"]


def test_agent_round_limit():
    from semantica_dataagent import document_reference_agent as agent
    calls = []
    def llm(*args):
        calls.append(1)
        return {"tool": "list_documents", "args": {}, "references": [{"doc_ref": "document:a/b.md", "reason": "依据"}]}
    result = agent.run([], None, {"list_documents": lambda: []}, max_rounds=2, wallclock_seconds=10, llm=llm)
    assert len(calls) == 2
    assert result == [{"doc_ref": "document:a/b.md", "reason": "依据"}]

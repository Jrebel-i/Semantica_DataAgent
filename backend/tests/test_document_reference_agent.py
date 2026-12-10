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

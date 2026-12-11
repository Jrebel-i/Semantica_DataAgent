"""Document shape and source-backed Markdown candidates."""

import pytest

DICTIONARY = """# shop.orders

| 字段名 | 类型 | 说明 |
| --- | --- | --- |
| order_id | bigint | 订单编号 |
| created_at | timestamp | 创建时间 |
"""
METRICS = """# 指标清单

| 指标名 | 公式 | 口径 | slug | table | dialect | concept_ref |
| --- | --- | --- | --- | --- | --- | --- |
| 订单数 | COUNT(order_id) | 全部订单 | order_count | shop.orders | doris | orders |
"""
POLICY = "# 审批制度\n如果金额超过限额，则必须提交审批。"
NARRATIVE = "# 季度分析报告\n本季度需求有所下降。\n\n| 月份 | 订单数 |\n| --- | --- |\n| 一月 | 42 |"
FAQ = "# 排障\nQ: 为什么任务失败？\nA: 检查日志中记录的错误。"


@pytest.mark.parametrize(
    ("body", "shape", "feature"),
    [
        (DICTIONARY, "data_dictionary", "field_columns"),
        (METRICS, "metric_list", "metric_formula"),
        (POLICY, "policy", "condition_action"),
        (NARRATIVE, "narrative", "narrative_heading"),
        (FAQ, "faq", "question_answer"),
    ],
)
def test_deterministic_shape(body, shape, feature):
    from semantica_dataagent.document_shape import identify

    def unexpected(_payload):
        pytest.fail("deterministic shape called the model")

    result = identify(body, "operations", unexpected)
    assert result.shape == shape
    assert feature in result.features
    assert result.method == "deterministic"


@pytest.mark.parametrize(
    ("answer", "shape", "method"),
    [
        ({"shape": "policy", "confidence": 0.9}, "policy", "llm"),
        ({"shape": "other", "confidence": 0.9}, "narrative", "fallback"),
        ({"shape": "faq", "confidence": 0.2}, "narrative", "fallback"),
        (None, "narrative", "fallback"),
    ],
)
def test_ambiguous_shape(answer, shape, method):
    from semantica_dataagent.document_shape import identify

    result = identify("一些备忘。", "faq", lambda _: answer)
    assert (result.shape, result.method) == (shape, method)
    assert result.features


def test_dictionary_candidates_keep_explicit_targets_and_skip_ragged_rows():
    from semantica_dataagent.markdown_tables import dictionary_candidates

    body = (
        "| 表名 | 说明 |\n| --- | --- |\n| shop.orders | 订单表 |\n\n"
        + DICTIONARY.replace("订单编号", r"订单\|编号")
        + "| broken | bigint |\n"
    )
    candidates = list(dictionary_candidates(body))
    assert [(item.target, item.patch) for item in candidates] == [
        (
            "table:shop.orders",
            {
                "version": 1,
                "tables": {
                    "shop.orders": {
                        "database": "shop",
                        "name": "orders",
                        "comment": "订单表",
                    }
                },
            },
        ),
        (
            "field:shop.orders.order_id",
            {
                "version": 1,
                "fields": {
                    "shop.orders.order_id": {
                        "database": "shop",
                        "table": "orders",
                        "name": "order_id",
                        "comment": "订单|编号",
                    }
                },
            },
        ),
        (
            "field:shop.orders.created_at",
            {
                "version": 1,
                "fields": {
                    "shop.orders.created_at": {
                        "database": "shop",
                        "table": "orders",
                        "name": "created_at",
                        "comment": "创建时间",
                    }
                },
            },
        ),
    ]


def test_dictionary_does_not_guess_target_or_parse_fenced_examples():
    from semantica_dataagent.markdown_tables import dictionary_candidates

    assert (
        list(dictionary_candidates(DICTIONARY.replace("# shop.orders", "# 字段说明")))
        == []
    )
    assert (
        list(dictionary_candidates("\x60\x60\x60md\n" + DICTIONARY + "\x60\x60\x60\n"))
        == []
    )

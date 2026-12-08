"""Completion criteria for a frozen category."""

from types import SimpleNamespace as Row

from semantica_dataagent import migration_obligations


def test_completion_requires_expressed_or_bound_obligations_and_complete_scan():
    calculate = getattr(migration_obligations, "completion_criteria", None)
    assert calculate is not None, "category completion criteria are unavailable"
    unit = Row(kind="chunk", scan_state="done", doc_ref="doc", unit_ref="u")
    obligation = Row(
        doc_ref="doc", obligation_key="key", status="unsettled", resolved_by=None
    )
    result = calculate([unit], [obligation], set(), set(), False)
    assert result == {
        "scan_complete": True,
        "all_expressed": False,
        "empty_category": False,
        "all_settled": False,
    }
    result = calculate([unit], [obligation], set(), {("doc", "key")}, False)
    assert result["all_expressed"] and result["all_settled"]
    obligation.resolved_by = "ruling"
    result = calculate([unit], [obligation], set(), set(), True)
    assert (
        not result["all_expressed"]
        and result["empty_category"]
        and result["all_settled"]
    )
    unit.scan_state = "pending"
    result = calculate([unit], [obligation], set(), set(), True)
    assert (
        not result["scan_complete"]
        and not result["empty_category"]
        and not result["all_settled"]
    )
    result = calculate([unit], [obligation], {("doc", "u")}, set(), True)
    assert result["scan_complete"] and result["empty_category"]


def test_completion_excludes_only_bindings_and_never_trusts_cached_status():
    calculate = migration_obligations.completion_criteria
    rows = [
        Row(doc_ref="doc", obligation_key="one", status="expressed", resolved_by=None),
        Row(
            doc_ref="doc", obligation_key="two", status="adjudicated", resolved_by=None
        ),
    ]
    result = calculate([], rows, set(), {("doc", "one")}, False)
    assert not result["all_expressed"] and not result["all_settled"]
    rows[1].resolved_by = "ruling"
    result = calculate([], rows, set(), {("doc", "one")}, False)
    assert result["all_expressed"] and result["all_settled"]
    assert not result["empty_category"]


def test_empty_category_needs_ruling_and_ignores_non_scannable_units():
    calculate = migration_obligations.completion_criteria
    ignored = Row(kind="no_unit", scan_state="pending", doc_ref="doc", unit_ref=None)
    assert not calculate([ignored], [], set(), set(), False)["empty_category"]
    result = calculate([ignored], [], set(), set(), True)
    assert (
        result["scan_complete"] and result["empty_category"] and result["all_settled"]
    )
    assert not result["all_expressed"]

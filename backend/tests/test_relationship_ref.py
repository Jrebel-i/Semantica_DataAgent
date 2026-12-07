import pytest

FROM = ("hive", "shop", "orders")
TO = ("hive", "shop", "users")
BASE = [("tenant_id", "tenant"), ("user_id", "id"), ("region_id", "region")]


@pytest.mark.parametrize(
    ("endpoints", "pairs", "same"),
    [
        pytest.param((FROM, TO), BASE, True, id="forward"),
        pytest.param(
            (TO, FROM),
            [("tenant", "tenant_id"), ("id", "user_id"), ("region", "region_id")],
            True,
            id="reversed",
        ),
        pytest.param((FROM, TO), [BASE[2], BASE[0], BASE[1]], True, id="reordered"),
        pytest.param(
            (FROM, TO),
            [("tenant_id", "id"), ("user_id", "tenant"), BASE[2]],
            False,
            id="one-side-swap",
        ),
        pytest.param((FROM, TO), BASE[:2], False, id="partial-overlap"),
    ],
)
def test_relationship_identity(endpoints, pairs, same):
    from semantica_dataagent.relationship_identity import relationship_ref

    expected = relationship_ref(FROM, TO, BASE)
    actual = relationship_ref(*endpoints, pairs)
    assert actual.startswith("relationship:")
    if same:
        assert actual == expected
    else:
        assert actual != expected


def test_relationship_identity_normalizes_warehouse_identifier_spelling():
    from semantica_dataagent.relationship_identity import relationship_ref

    assert relationship_ref(
        (" HIVE ", '"SHOP"', "`Orders`"), TO, [("`USER_ID`", '"ID"')]
    ) == relationship_ref(FROM, TO, [("user_id", "id")])
    assert relationship_ref(FROM, TO, [('user"id', "id")]) != relationship_ref(
        FROM, TO, [("userid", "id")]
    )


def test_relationship_identity_keeps_endpoint_scope_and_component_boundaries():
    from semantica_dataagent.relationship_identity import relationship_ref

    assert relationship_ref(FROM, TO, BASE) != relationship_ref(
        ("other", "shop", "orders"), TO, BASE
    )
    assert relationship_ref(("a.b", "c", "d"), TO, BASE) != relationship_ref(
        ("a", "b.c", "d"), TO, BASE
    )


def test_self_join_only_normalizes_whole_direction():
    from semantica_dataagent.relationship_identity import relationship_ref

    expected = relationship_ref(FROM, FROM, [("a", "x"), ("b", "y")])
    assert relationship_ref(FROM, FROM, [("y", "b"), ("x", "a")]) == expected
    assert relationship_ref(FROM, FROM, [("x", "a"), ("b", "y")]) != expected


@pytest.mark.parametrize("legacy_sql", [False, True], ids=["structured", "legacy-sql"])
def test_relationship_constructors_agree(legacy_sql):
    from semantica_dataagent.fk_probing import FkCandidate
    from semantica_dataagent.knowledge import reference
    from semantica_dataagent.relationship_identity import relationship_ref
    from semantica_dataagent.semantic_overrides import _relationship_key
    from semantica_dataagent.sql_validation import _relationship_ref

    from_columns = [left for left, _ in BASE]
    to_columns = [right for _, right in BASE]
    data = {
        "name": "orders_user",
        "from_catalog": FROM[0],
        "from_database": FROM[1],
        "from_table": FROM[2],
        "from_columns": from_columns,
        "to_catalog": TO[0],
        "to_database": TO[1],
        "to_table": TO[2],
        "to_columns": to_columns,
        "cardinality": "ManyToOne",
    }
    candidate = FkCandidate(
        from_table=".".join(FROM),
        from_catalog=FROM[0],
        from_database=FROM[1],
        from_table_name=FROM[2],
        from_columns=from_columns,
        to_table=".".join(TO),
        to_catalog=TO[0],
        to_database=TO[1],
        to_table_name=TO[2],
        to_columns=to_columns,
    )
    sql_data = data
    if legacy_sql:
        sql_data = {
            "name": "sql_join",
            "from_table": candidate.to_table,
            "from_columns": to_columns[::-1],
            "to_table": candidate.from_table,
            "to_columns": from_columns[::-1],
        }
    expected = relationship_ref(FROM, TO, BASE)
    assert reference("relationship", data) == expected
    assert _relationship_key({**data, "name": "override_name"}) == expected
    assert candidate.target_ref() == expected
    assert _relationship_ref(sql_data) == expected
    assert _relationship_ref({**sql_data, "ref": "relationship:published"}) == (
        "relationship:published"
    )

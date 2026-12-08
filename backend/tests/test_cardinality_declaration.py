"""Sampled FK cardinality and the administrator confirmation path."""

import json
import sqlite3
from contextlib import closing

import pytest
from semantica_dataagent.fk_probing import FkCandidate, build_inclusion_probe_sql
from semantica_dataagent.relationship_identity import relationship_ref
from test_plan_gate import ITEMS, ORDERS_TABLE, _plan
from test_plan_gate import client as query_client
from test_plan_gate import published as published_query

client = query_client
published = published_query

PATH = "/api/v1/relationships/cardinality"
REF = relationship_ref(
    (None, "shop", "orders"), (None, "shop", "items"), [("id", "order_id")]
)
JOIN = "SELECT SUM(o.total) FROM shop.orders o JOIN shop.items i ON o.id = i.order_id"


def test_probe_counts_valid_rows_and_distinct_composite_keys():
    candidate = FkCandidate(
        "shop.orders",
        None,
        "shop",
        "orders",
        ["a", "b"],
        "shop.items",
        None,
        "shop",
        "items",
        ["x", "y"],
    )
    sql = build_inclusion_probe_sql(
        candidate,
        from_partitions=[],
        to_partitions=[],
        sample_limit=10,
        from_is_partitioned=False,
        to_is_partitioned=False,
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            ATTACH ':memory:' AS shop;
            CREATE TABLE shop.orders (a INT, b INT);
            CREATE TABLE shop.items (x INT, y INT);
            INSERT INTO shop.orders VALUES (1, 1), (1, 1), (1, 2), (1, NULL), (2, 1);
            INSERT INTO shop.items VALUES (1, 1), (1, 2), (1, 3), (NULL, 1);
        """)
        cursor = db.execute(sql)
        assert dict(
            zip((column[0] for column in cursor.description), cursor.fetchone())
        ) == {
            "sample_distinct_count": 3,
            "matched_count": 2,
            "from_valid_row_count": 4,
            "to_valid_row_count": 3,
            "to_distinct_key_count": 3,
        }


def test_probe_counts_each_side_before_mixed_type_matches():
    candidate = FkCandidate(
        "shop.orders",
        None,
        "shop",
        "orders",
        ["id"],
        "shop.items",
        None,
        "shop",
        "items",
        ["order_id"],
    )
    sql = build_inclusion_probe_sql(
        candidate,
        from_partitions=[],
        to_partitions=[],
        sample_limit=10,
        from_is_partitioned=False,
        to_is_partitioned=False,
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            ATTACH ':memory:' AS shop;
            CREATE TABLE shop.orders (id INT);
            CREATE TABLE shop.items (order_id TEXT);
            INSERT INTO shop.orders VALUES (1);
            INSERT INTO shop.items VALUES ('1'), ('01'), ('1');
        """)
        cursor = db.execute(sql)
        assert dict(
            zip((column[0] for column in cursor.description), cursor.fetchone())
        ) == {
            "sample_distinct_count": 1,
            "matched_count": 1,
            "from_valid_row_count": 1,
            "to_valid_row_count": 3,
            "to_distinct_key_count": 2,
        }


@pytest.mark.parametrize(
    "source, cardinality", [(None, None), ("probed", "one_to_one")]
)
@pytest.mark.parametrize(
    "sql",
    [
        JOIN,
        "SELECT SUM(o.total) FROM shop.items i JOIN shop.orders o ON i.order_id = o.id",
    ],
)
def test_gate_lists_relationship_to_confirm(
    client, published, source, cardinality, sql
):
    metrics, relationships, _ = published
    metrics[0]["dependencies_json"] = json.dumps({"relationship_refs": [REF]})
    relationship = {
        "ref": REF,
        "from_columns": ["id"],
        "to_columns": ["order_id"],
    }
    if source is not None:
        relationship.update(cardinality=cardinality, cardinality_source=source)
    relationships.append(
        {
            "left_ref": ORDERS_TABLE["ref"],
            "right_ref": ITEMS["ref"],
            "relationship": relationship,
        }
    )
    response = _plan(client, sql)
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "cardinality_unknown"
    assert "confirmable_relationships" in detail["message"]
    assert "/api/v1/relationships/cardinality" in detail["message"]
    assert 'semantic_mode: "manual"' in detail["message"]
    assert detail.get("confirmable_relationships") == [
        {
            **relationship,
            "from_ref": ORDERS_TABLE["ref"],
            "to_ref": ITEMS["ref"],
            "cardinality": cardinality or "unknown",
            "cardinality_source": source,
        }
    ]


@pytest.mark.parametrize(
    "from_rows,to_rows,expected",
    [
        (3, 2, "one_to_one"),
        (4, 2, "many_to_one"),
        (3, 5, "one_to_many"),
        (4, 5, "many_to_many"),
        (None, 5, "unknown"),
        (2, 5, "unknown"),
    ],
)
def test_probe_infers_cardinality_in_relationship_direction(
    from_rows, to_rows, expected
):
    from semantica_dataagent.fk_probing import FkProbeOutcome

    candidate = FkCandidate(
        "shop.orders",
        None,
        "shop",
        "orders",
        ["id"],
        "shop.items",
        None,
        "shop",
        "items",
        ["order_id"],
    )
    evidence = FkProbeOutcome(
        candidate,
        "passed",
        "passed",
        sample_distinct_count=3,
        from_valid_row_count=from_rows,
        to_valid_row_count=to_rows,
        to_distinct_key_count=2,
    ).to_evidence()
    assert (evidence["cardinality"], evidence["cardinality_source"]) == (
        expected,
        "probed",
    )


def test_admin_declaration_validates_refs_and_changes_next_plan(
    client, published, monkeypatch
):
    from semantica_dataagent import knowledge
    from semantica_dataagent.db import generation_pointer, sessions

    with sessions().begin() as db:
        generation_pointer(db).generation = "published_orders"
    metrics, relationships, _ = published
    metrics[0]["dependencies_json"] = json.dumps({"relationship_refs": [REF]})
    relation = {
        "ref": REF,
        "from_columns": ["id"],
        "to_columns": ["order_id"],
        "cardinality": "one_to_one",
        "cardinality_source": "probed",
    }
    relationships.append(
        {
            "left_ref": ORDERS_TABLE["ref"],
            "right_ref": ITEMS["ref"],
            "relationship": relation,
        }
    )
    monkeypatch.setattr(knowledge, "read_graph", lambda _: object())

    def execute(_, query, parameters):
        assert parameters["generation"] == "published_orders"
        declarations = parameters["declarations"]
        missing = [item["ref"] for item in declarations if item["ref"] != REF]
        conflicts = [
            item["ref"]
            for item in declarations
            if item["ref"] == REF
            and relation["cardinality_source"] == "declared"
            and item["cardinality"] != relation["cardinality"]
        ]
        if not missing and not conflicts:
            relation.update(
                cardinality=declarations[0]["cardinality"],
                cardinality_source="declared",
            )
        return [{"unresolved": missing, "conflicts": conflicts}]

    monkeypatch.setattr(knowledge, "execute", execute)
    c, headers = client
    declaration = {"ref": REF, "cardinality": "one_to_one"}
    assert _plan(client, JOIN).status_code == 422
    for invalid in (
        [],
        [declaration, declaration],
        [{**declaration, "cardinality": "unknown"}],
        [{**declaration, "cardinality_source": "declared"}],
    ):
        response = c.post(PATH, headers=headers, json={"declarations": invalid})
        assert response.status_code == 422, response.text

    missing = c.post(
        PATH,
        headers=headers,
        json={
            "declarations": [
                declaration,
                {**declaration, "ref": "relationship:missing"},
            ]
        },
    )
    assert missing.status_code == 404, missing.text
    assert _plan(client, JOIN).status_code == 422

    result = c.post(PATH, headers=headers, json={"declarations": [declaration]})
    assert result.status_code == 200, result.text
    assert result.json() == {
        "generation": "published_orders",
        "relationship_refs": [REF],
    }
    assert relation["cardinality_source"] == "declared"
    conflict = c.post(
        PATH,
        headers=headers,
        json={"declarations": [{**declaration, "cardinality": "one_to_many"}]},
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["detail"]["relationship_refs"] == [REF]
    plan = _plan(client, JOIN)
    assert plan.status_code == 200, plan.text

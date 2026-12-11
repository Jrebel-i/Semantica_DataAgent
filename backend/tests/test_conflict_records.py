"""Persistent side-by-side conflict records for document extraction (#965)."""

from fastapi.testclient import TestClient
from test_auto_build import configure, headers

from semantica_dataagent import conflict_records
from semantica_dataagent.app import app
from semantica_dataagent.db import ConflictRecord, sessions


def _observe(
    *, doc_ref: str, quote: str, statement: str, category: str = "policy"
) -> str:
    with sessions().begin() as db:
        row = conflict_records.observe(
            db,
            project_id="default",
            category=category,
            target_key="concept:refund_window",
            doc_ref=doc_ref,
            section_ref="section:" + "a" * 64,
            content_version="v1",
            statement=statement,
            source_quote=quote,
        )
        db.flush()
        return row.id


def test_conflicts_are_saved_side_by_side_and_new_evidence_supersedes(
    tmp_path, monkeypatch
):
    configure(tmp_path, monkeypatch)
    first = _observe(
        doc_ref="document:policy/refund-a.md",
        quote="退款窗口为 7 天",
        statement="退款窗口为 7 天",
    )
    second = _observe(
        doc_ref="document:policy/refund-b.md",
        quote="退款窗口为 15 天",
        statement="退款窗口为 15 天",
    )
    with sessions()() as db:
        rows = conflict_records.list_records(db, project_id="default")
        assert {row.status for row in rows} == {"open"}
        assert {row.source_quote for row in rows} == {
            "退款窗口为 7 天",
            "退款窗口为 15 天",
        }
        assert first != second

    with sessions().begin() as db:
        conflict_records.adjudicate(
            db,
            project_id="default",
            record_id=first,
            status="adjudicated",
            reviewer_id="reviewer",
            note="以 A 为准",
        )
    with sessions()() as db:
        assert db.get(ConflictRecord, second).status == "superseded"
        assert db.get(ConflictRecord, first).status == "adjudicated"

    third = _observe(
        doc_ref="document:policy/refund-c.md",
        quote="退款窗口为 30 天",
        statement="退款窗口为 30 天",
    )
    with sessions()() as db:
        assert db.get(ConflictRecord, first).status == "superseded"
        assert db.get(ConflictRecord, third).status == "open"
        assert [
            row.doc_ref
            for row in conflict_records.list_records(
                db, project_id="default", status="open", category="policy"
            )
        ] == ["document:policy/refund-c.md"]
        assert (
            conflict_records.list_records(db, project_id="default", category="metrics")
            == []
        )


def test_conflict_query_and_adjudication_routes(tmp_path, monkeypatch):
    token = configure(tmp_path, monkeypatch)
    _observe(
        doc_ref="document:policy/refund-a.md",
        quote="退款窗口为 7 天",
        statement="退款窗口为 7 天",
    )
    with TestClient(app, headers=headers(token)) as client:
        response = client.get(
            "/api/v1/projects/default/conflict-records",
            params={"category": "policy", "status": "open"},
        )
        assert response.status_code == 200, response.text
        (row,) = response.json()
        assert row["target_key"] == "concept:refund_window"
        response = client.post(
            f"/api/v1/projects/default/conflict-records/{row['id']}/adjudicate",
            json={"status": "adjudicated", "note": "以 A 为准"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "adjudicated"


def test_coverage_conflicts_are_persisted_side_by_side(tmp_path, monkeypatch):
    from semantica_dataagent import coverage

    configure(tmp_path, monkeypatch)
    statements = [
        (
            "document:policy/refund-a.md",
            "退款窗口为 7 天",
            "section:a",
        ),
        (
            "document:policy/refund-b.md",
            "退款窗口为 15 天",
            "section:b",
        ),
    ]
    with sessions().begin() as db:
        for doc_ref, quote, section_ref in statements:
            assert coverage.record_unit(
                db,
                {
                    "project_id": "default",
                    "generation": "g1",
                    "doc_ref": doc_ref,
                    "unit_ref": "chunk:" + doc_ref[-1],
                },
                "policy",
                1,
                [
                    {
                        "statement_key": "statement:" + doc_ref[-1],
                        "disposition": "conflict",
                        "evidence": {
                            "target_key": "concept:refund_window",
                            "section_ref": section_ref,
                            "content_version": "v1",
                            "statement": quote,
                            "source_quote": quote,
                        },
                    }
                ],
            )
    with sessions()() as db:
        rows = conflict_records.list_records(
            db, project_id="default", target_key="concept:refund_window"
        )
        assert {(row.doc_ref, row.source_quote) for row in rows} == {
            ("document:policy/refund-a.md", "退款窗口为 7 天"),
            ("document:policy/refund-b.md", "退款窗口为 15 天"),
        }
        assert {row.status for row in rows} == {"open"}

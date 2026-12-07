from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml
from cryptography.fernet import Fernet

from semantica_dataagent import discovery_context, knowledge, project_context
from semantica_dataagent.app import app
from semantica_dataagent.db import CorrectionProposal, sessions

_DOC_REF = "document:metrics/orders.md"


def test_discovery_context_is_a_read_only_rest_contract():
    paths = app.openapi()["paths"]
    assert set(paths.get("/api/v1/discovery/context", {})) == {"get"}


@pytest.fixture
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    from semantica_dataagent.cli import initialize

    initialize()


def _project() -> project_context.ProjectContext:
    return project_context.ProjectContext.from_values(
        {"knowledge_generation": "doc_test"}
    )


def _proposal(
    proposal_id: str,
    *,
    target: str,
    original: str = "",
    source: str = "discovery",
    status: str = "pending",
    doc_ref: str = _DOC_REF,
    target_kind: str = "override",
) -> CorrectionProposal:
    return CorrectionProposal(
        project_id="default",
        id=proposal_id,
        owner_id="owner",
        status=status,
        source=source,
        target_kind=target_kind,
        target=target,
        original=original,
        patch="",
        diff="",
        reason="",
        gate_report=json.dumps(
            {"evidence": {"trigger_evidence": {"document_ref": doc_ref}}}
        ),
    )


def _binding_row(ref: str, name: str, description: str = "一句摘要。后文") -> dict:
    return {
        "evidence_ref": f"evidence:{ref}",
        "ref": ref,
        "name": name,
        "description": description,
    }


def test_build_document_context_uses_legacy_path_when_legacy_owner_uncovered(
    monkeypatch: pytest.MonkeyPatch,
):
    def execute(_graph, query, _params):
        if "OPTIONAL MATCH (owner:SDAEntity" in query:
            return [_binding_row("concept:new-owner", "新概念")]
        if "REFERENCED_BY" in query:
            return [{"ref": "concept:old-owner"}]
        raise AssertionError(query)

    monkeypatch.setattr(knowledge, "execute", execute)
    monkeypatch.setattr(
        discovery_context,
        "_candidates",
        lambda *args, **kwargs: pytest.fail("语义候选不应在旧路径构造"),
    )
    monkeypatch.setattr(
        discovery_context,
        "_pending",
        lambda *args, **kwargs: pytest.fail("在途提案不应在旧路径读取"),
    )
    legacy = [{"slug": "old-concept", "name": "旧概念"}]

    context = discovery_context.build_document_context(
        object(),
        _project(),
        _DOC_REF,
        [{"chunk_ref": f"{_DOC_REF}#chunk-1", "content": "订单"}],
        discovery_context.BackfillState(complete=True, needs_reconciliation=0),
        legacy,
    )

    assert context.strong_bindings == []
    assert context.semantic_candidates == []
    assert context.pending_proposals == []
    assert context.legacy_bindings_match is False
    assert context.legacy_concepts == legacy


def test_build_document_context_uses_new_path_when_legacy_owners_covered(
    monkeypatch: pytest.MonkeyPatch,
):
    candidate = discovery_context.ChunkCandidates(
        chunk_ref=f"{_DOC_REF}#chunk-1",
        candidates=[
            discovery_context.ContextItem(
                ref="concept:semantic", name="语义", summary="摘要"
            )
        ],
    )
    pending = [
        discovery_context.PendingItem(
            id="proposal-1", target_slug="new-owner", action="create"
        )
    ]

    def execute(_graph, query, _params):
        if "OPTIONAL MATCH (owner:SDAEntity" in query:
            return [_binding_row("concept:old-owner", "旧概念")]
        if "REFERENCED_BY" in query:
            return [{"ref": "concept:old-owner"}]
        raise AssertionError(query)

    monkeypatch.setattr(knowledge, "execute", execute)
    monkeypatch.setattr(discovery_context, "_candidates", lambda *args: [candidate])
    monkeypatch.setattr(discovery_context, "_pending", lambda *args: pending)

    context = discovery_context.build_document_context(
        object(),
        _project(),
        _DOC_REF,
        [{"chunk_ref": f"{_DOC_REF}#chunk-1", "content": "订单"}],
        discovery_context.BackfillState(complete=True, needs_reconciliation=0),
        [{"slug": "legacy", "name": "旧概念"}],
    )

    assert context.strong_bindings == [
        discovery_context.ContextItem(
            ref="concept:old-owner", name="旧概念", summary="一句摘要。"
        )
    ]
    assert context.semantic_candidates == [candidate]
    assert context.pending_proposals == pending
    assert context.legacy_bindings_match is True
    assert context.legacy_concepts == []


def test_discovery_context_pending_action_uses_original_snapshot(database):
    with sessions().begin() as db:
        db.add(
            _proposal(
                "a-update",
                target="concept:existing",
                original=yaml.safe_dump(
                    {"concepts": {"existing": {"name": "已有概念"}}},
                    allow_unicode=True,
                ),
            )
        )
        db.add(
            _proposal(
                "b-create",
                target="concept:new-concept",
                original=yaml.safe_dump(
                    {"concepts": {"existing": {"name": "已有概念"}}},
                    allow_unicode=True,
                ),
            )
        )

    assert discovery_context._pending("default", _DOC_REF) == [
        discovery_context.PendingItem(
            id="a-update", target_slug="existing", action="update"
        ),
        discovery_context.PendingItem(
            id="b-create", target_slug="new-concept", action="create"
        ),
    ]


def test_discovery_context_pending_skips_non_discovery_sources(database):
    with sessions().begin() as db:
        db.add(
            _proposal(
                "a-discovery",
                target="concept:discovery-owner",
                source="discovery",
            )
        )
        db.add(
            _proposal(
                "b-manual",
                target="concept:manual-owner",
                source="manual",
            )
        )
        db.add(
            _proposal(
                "c-other-document",
                target="concept:other-document",
                doc_ref="document:metrics/returns.md",
            )
        )
        db.add(
            _proposal(
                "d-approved",
                target="concept:approved-owner",
                status="approved",
            )
        )

    assert discovery_context._pending("default", _DOC_REF) == [
        discovery_context.PendingItem(
            id="a-discovery", target_slug="discovery-owner", action="create"
        )
    ]


class _BackfillGraph:
    def __init__(self) -> None:
        self.reference_edges: list[dict] = []
        self.recheck_rows: dict[tuple[str, str], list[dict]] = {}
        self.backfilled: dict[tuple[str, str], list[dict]] = {}
        self.markers: dict[tuple[str, str], int] = {}
        self.category_counts: dict[tuple[str, str], dict[str, int]] = {}
        self.write_queries: list[str] = []
        self.constraint_queries: list[str] = []
        self.closed = False

    def close(self) -> None:
        self.closed = True


def _install_backfill(monkeypatch: pytest.MonkeyPatch, graph: _BackfillGraph) -> None:
    monkeypatch.setattr(knowledge, "graph", lambda _values: graph)

    def execute(_store, query, params):
        if "AS needs_reconciliation_by_category" in query:
            key = (params["generation"], _project().project_id)
            if key not in graph.markers:
                return []
            return [
                {
                    "needs_reconciliation": graph.markers[key],
                    "needs_reconciliation_by_category": json.dumps(
                        graph.category_counts[key]
                    ),
                }
            ]
        if "CREATE CONSTRAINT" in query or "DROP CONSTRAINT" in query:
            graph.constraint_queries.append(query)
            return []
        if "REFERENCED_BY" in query and "WHERE NOT EXISTS" in query:
            return list(graph.reference_edges)
        if "HAS_CHUNK" in query:
            return list(
                graph.recheck_rows.get((params["owner_ref"], params["doc_ref"]), [])
            )
        if "MERGE (m:SDAEntity:SDAReconciliationBackfill" in query:
            assert "SDABackfilledEvidence" in query
            assert "DETACH DELETE e" in query
            key = (params["generation"], params["project_id"])
            graph.backfilled[key] = [dict(row) for row in params["rows"]]
            graph.markers[key] = params["needs_reconciliation"]
            graph.category_counts[key] = json.loads(
                params["needs_reconciliation_by_category"]
            )
            graph.write_queries.append(query)
            return []
        raise AssertionError(query)

    monkeypatch.setattr(knowledge, "execute", execute)


def test_backfill_writes_backfilled_label_and_replaces_same_generation(
    database, monkeypatch: pytest.MonkeyPatch
):
    graph = _BackfillGraph()
    _install_backfill(monkeypatch, graph)
    first_doc = _DOC_REF
    second_doc = "document:metrics/returns.md"
    graph.reference_edges = [
        {
            "owner_ref": "concept:orders",
            "doc_ref": first_doc,
            "category": "metrics",
        }
    ]

    first = discovery_context.backfill(_project())

    key = ("doc_test", "default")
    assert first == discovery_context.BackfillState(
        complete=True, needs_reconciliation=0
    )
    assert graph.closed is True
    assert [row["owner_ref"] for row in graph.backfilled[key]] == ["concept:orders"]
    assert [row["attribute"] for row in graph.backfilled[key]] == ["references"]
    assert [row["owner_kind"] for row in graph.backfilled[key]] == ["concept"]
    assert graph.markers[key] == 0
    assert len(graph.write_queries) == 1

    graph.reference_edges = [
        {
            "owner_ref": "concept:refunds",
            "doc_ref": second_doc,
            "category": "metrics",
        }
    ]

    second = discovery_context.backfill(_project())

    assert second == discovery_context.BackfillState(
        complete=True, needs_reconciliation=0
    )
    assert [row["owner_ref"] for row in graph.backfilled[key]] == ["concept:refunds"]
    assert [row["doc_ref"] for row in graph.backfilled[key]] == [second_doc]
    assert all(row["owner_ref"] != "concept:orders" for row in graph.backfilled[key])
    assert graph.markers[key] == 0
    assert len(graph.write_queries) == 2


def test_backfill_migrates_legacy_constraint_name(database, monkeypatch):
    graph = _BackfillGraph()
    _install_backfill(monkeypatch, graph)

    discovery_context.backfill(_project())

    assert len(graph.constraint_queries) == 2
    drop, create = graph.constraint_queries
    assert "DROP CONSTRAINT sda_reconciliation_backfill_key IF EXISTS" in drop
    assert "CREATE CONSTRAINT reconciliation_backfill_key IF NOT EXISTS" in create
    assert "sda_reconciliation_backfill_key" not in create


@pytest.mark.parametrize("unmatched_rows", [0, 2], ids=["no-match", "ambiguous-match"])
def test_backfill_counts_approved_hints_without_unique_match(
    database, monkeypatch: pytest.MonkeyPatch, unmatched_rows: int
):
    graph = _BackfillGraph()
    _install_backfill(monkeypatch, graph)
    section = "订单数"
    content = "订单数按创建时间统计。"
    section_instance = {
        "ref": f"{_DOC_REF}#section-1",
        "section_path": "历史指标 / 订单数",
        "line_start": 1,
        "line_end": 3,
        "anchor_sha256": "anchor",
    }
    match = {
        "content": content,
        "section": section,
        "category": "metrics",
        "section_instance": section_instance,
    }
    hint = {
        "document_ref": _DOC_REF,
        "section": section,
        "chunk_sha256": hashlib.sha256(content.encode()).hexdigest(),
    }
    with sessions().begin() as db:
        for proposal_id, target in (
            ("a-unique", "concept:unique-owner"),
            ("b-unmatched", "concept:unmatched-owner"),
        ):
            proposal = _proposal(
                proposal_id,
                target=target,
                status="approved",
            )
            proposal.gate_report = json.dumps({"evidence": {"trigger_evidence": hint}})
            db.add(proposal)
    graph.recheck_rows = {
        ("concept:unique-owner", _DOC_REF): [match],
        ("concept:unmatched-owner", _DOC_REF): [match] * unmatched_rows,
    }

    state = discovery_context.backfill(_project())

    key = ("doc_test", "default")
    assert state == discovery_context.BackfillState(
        complete=True, needs_reconciliation=1
    )
    assert graph.markers[key] == 1
    assert discovery_context.backfill_health(graph, _project()) == (
        True,
        {"metrics": 1},
    )
    assert [row["owner_ref"] for row in graph.backfilled[key]] == [
        "concept:unique-owner"
    ]
    assert graph.backfilled[key][0]["attribute"] == "definition"
    assert graph.backfilled[key][0]["section_ref"] == section_instance["ref"]

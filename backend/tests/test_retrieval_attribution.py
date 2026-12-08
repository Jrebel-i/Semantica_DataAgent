"""Reverse navigation for retrieval hits and answer citations (#702)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from semantica_dataagent import knowledge, retrieval_attribution, table_api
from semantica_dataagent.agent_runner import DONE, AgentEvent
from semantica_dataagent.auth import Requester
from semantica_dataagent.db import Conversation, Turn, sessions
from semantica_dataagent.knowledge_refs import knowledge_ref

REV_A = "a" * 32
REV_B = "b" * 32
ENTRY_ID = "orders/policy"


@pytest.fixture
def initialized(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATAAGENT_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("DATAAGENT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    from semantica_dataagent.cli import initialize

    token = initialize()
    retrieval_attribution.reset_failure_counts()
    return token, tmp_path / "app.db"


def _seed_turn(
    owner_id: str = "owner",
    project_id: str = "default",
    sequence: int = 1,
    *,
    source: str | None = "online",
    status: str = "running",
) -> tuple[str, int]:
    now = datetime.now(UTC)
    conversation = Conversation(
        id=f"conversation-{project_id}-{sequence}",
        owner_id=owner_id,
        project_id=project_id,
        title="question",
        agent="pi",
        agent_profile_id=None,
        provider_id="provider",
        model="model",
        created_at=now,
        updated_at=now,
        pinned_at=None,
        archived_at=None,
    )
    turn = Turn(
        conversation_id=conversation.id,
        provider_id=conversation.provider_id,
        model=conversation.model,
        effort=None,
        sequence=sequence,
        question="question",
        skill_name=None,
        source=source,
        status=status,
        answer="",
        sql="[]",
        citations="[]",
        error=None,
        started_at=now,
        finished_at=None,
    )
    with sessions().begin() as db:
        db.add(conversation)
        db.flush()
        db.add(turn)
        db.flush()
        conversation_id = conversation.id
        turn_id = turn.id
    return conversation_id, turn_id


def _hit(ref: str, revision: str, score: float = 0.9) -> dict:
    return {
        "ref": f"document:model/{ENTRY_ID}.md",
        "type": "document",
        "score": score,
        "sources": ["exact", "vector"],
        "knowledge_refs": [knowledge_ref(ref, revision)],
    }


def _result(generation: str, hit: dict) -> knowledge.SearchResult:
    return knowledge.SearchResult(
        hits=[hit],
        project_id="default",
        project_type="warehouse",
        generation=generation,
        ranking_version=knowledge.RANKING_VERSION,
        rerank_enabled=False,
        rerank_status="off",
        rerank_reason="test",
        rerank_model=None,
        rerank_candidate_count=0,
        rerank_elapsed_ms=0.0,
        policy_fingerprint="test",
    )


def _record_hit(
    conversation_id: str,
    turn_id: int,
    generation: str,
    revision: str,
) -> None:
    retrieval_attribution.record_search_hits(
        _result(generation, _hit(ENTRY_ID, revision)),
        query="not persisted",
        conversation_id=conversation_id,
        turn_id=turn_id,
    )


def _complete_turn(turn_id: int) -> None:
    with sessions().begin() as db:
        row = db.get(Turn, turn_id)
        assert row is not None
        row.status = "completed"


def _record_cited_answer(
    conversation_id: str,
    turn_id: int,
    generation: str,
    revision: str,
) -> str:
    ref = knowledge_ref(ENTRY_ID, revision)
    _record_hit(conversation_id, turn_id, generation, revision)
    _complete_turn(turn_id)
    assert (
        retrieval_attribution.record_answer_citations(
            turn_id, [{"ref": ref, "type": "knowledge"}]
        )
        == 1
    )
    return ref


def test_entry_reverse_lookup_is_scoped_to_generation_and_revision(initialized):
    first_conversation, first_turn = _seed_turn(sequence=1)
    first_ref = _record_cited_answer(first_conversation, first_turn, "gen_a", REV_A)
    second_conversation, second_turn = _seed_turn(sequence=2)
    second_ref = _record_cited_answer(second_conversation, second_turn, "gen_b", REV_B)

    first = retrieval_attribution.citations_for_entry(
        "default", ENTRY_ID, generation="gen_a"
    )
    [first_citation] = first
    assert first_citation["cited_at"] is not None
    assert {
        key: first_citation[key]
        for key in (
            "conversation_id",
            "turn_id",
            "sequence",
            "generation",
            "ref",
            "rev",
        )
    } == {
        "conversation_id": first_conversation,
        "turn_id": first_turn,
        "sequence": 1,
        "generation": "gen_a",
        "ref": first_ref,
        "rev": REV_A,
    }

    second = retrieval_attribution.citations_for_entry(
        "default", ENTRY_ID, generation="gen_b", rev=REV_B
    )
    assert [(row["conversation_id"], row["ref"]) for row in second] == [
        (second_conversation, second_ref)
    ]
    assert (
        retrieval_attribution.citations_for_entry(
            "default", ENTRY_ID, generation="gen_a", rev=REV_B
        )
        == []
    )
    assert (
        retrieval_attribution.citations_for_entry(
            "other_project", ENTRY_ID, generation="gen_a"
        )
        == []
    )


def test_search_attribution_persists_digest_not_raw_query(initialized):
    conversation, turn = _seed_turn()
    query = "query that must not be persisted"
    retrieval_attribution.record_search_hits(
        _result("gen_a", _hit(ENTRY_ID, REV_A)),
        query=query,
        conversation_id=conversation,
        turn_id=turn,
    )

    _, db_path = initialized
    with sqlite3.connect(db_path) as db:
        rows = db.execute("SELECT * FROM knowledge_retrieval_hits").fetchall()
    assert query not in json.dumps(rows, ensure_ascii=False)
    assert rows[0][6] == hashlib.sha256(query.encode()).hexdigest()


def test_ambiguous_cross_generation_ref_is_not_attributed_to_either_side(initialized):
    conversation, turn = _seed_turn()
    ref = knowledge_ref(ENTRY_ID, REV_A)
    for generation in ("gen_a", "gen_b"):
        retrieval_attribution.record_search_hits(
            _result(generation, _hit(ENTRY_ID, REV_A)),
            query="same revision in two generations",
            conversation_id=conversation,
            turn_id=turn,
        )
    _complete_turn(turn)

    assert (
        retrieval_attribution.record_answer_citations(
            turn, [{"ref": ref, "type": "knowledge"}]
        )
        == 0
    )
    for generation in ("gen_a", "gen_b"):
        assert (
            retrieval_attribution.citations_for_entry(
                "default", ENTRY_ID, generation=generation
            )
            == []
        )


def test_search_attribution_failure_does_not_block_hits(
    initialized, monkeypatch: pytest.MonkeyPatch
):
    from semantica_dataagent import app, mcp_context

    conversation, turn = _seed_turn()
    result = _result("gen_a", _hit(ENTRY_ID, REV_A))

    monkeypatch.setattr(
        table_api, "search_knowledge_with_meta", lambda *args, **kwargs: result
    )

    def fail(*args, **kwargs):
        raise RuntimeError("attribution store offline")

    monkeypatch.setattr(retrieval_attribution, "record_search_hits", fail)
    requester = Requester(id="owner", role="admin", token="token")
    with mcp_context.bind_mcp_context(
        requester, conversation, str(turn), project_id="default"
    ):
        hits = app.search_knowledge("query", "all", 5)

    assert hits == result.hits
    assert retrieval_attribution.failure_counts() == {"search_hits": 1}


def test_answer_attribution_failure_does_not_block_turn_completion(
    initialized, monkeypatch: pytest.MonkeyPatch
):
    from semantica_dataagent.conversation_api import _finish_turn

    conversation, turn = _seed_turn()
    ref = knowledge_ref(ENTRY_ID, REV_A)
    _record_hit(conversation, turn, "gen_a", REV_A)

    def fail(*args, **kwargs):
        raise RuntimeError("attribution store offline")

    monkeypatch.setattr(retrieval_attribution, "record_answer_citations", fail)
    event = AgentEvent(
        DONE,
        {
            "text": "answer",
            "sql": [],
            "citations": [{"ref": ref, "type": "knowledge"}],
        },
    )
    _finish_turn(turn, "completed", event)

    with sessions()() as db:
        finished = db.get(Turn, turn)
        assert finished.status == "completed"
        assert json.loads(finished.citations) == [{"ref": ref, "type": "knowledge"}]
    assert retrieval_attribution.failure_counts() == {"answer_citations": 1}


def test_citation_without_a_matching_hit_is_not_attributed(initialized):
    conversation, turn = _seed_turn()
    _record_hit(conversation, turn, "gen_a", REV_A)
    _complete_turn(turn)

    other_ref = knowledge_ref("orders/other", REV_A)
    assert (
        retrieval_attribution.record_answer_citations(
            turn, [{"ref": other_ref, "type": "knowledge"}]
        )
        == 0
    )
    assert (
        retrieval_attribution.citations_for_entry(
            "default", "orders/other", generation="gen_a"
        )
        == []
    )


def test_search_and_completed_turn_wire_hits_to_answer_citation(
    initialized, monkeypatch: pytest.MonkeyPatch
):
    from semantica_dataagent import app as app_module
    from semantica_dataagent import mcp_context
    from semantica_dataagent.auth import Requester
    from semantica_dataagent.conversation_api import _finish_turn

    conversation, turn = _seed_turn()
    result = _result("gen_a", _hit(ENTRY_ID, REV_A))
    monkeypatch.setattr(
        table_api, "search_knowledge_with_meta", lambda *args, **kwargs: result
    )

    with mcp_context.bind_mcp_context(
        Requester(id="owner", role="admin", token="token"),
        conversation,
        str(turn),
        project_id="default",
    ):
        assert app_module.search_knowledge("query", "all", 5) == result.hits

    assert (
        retrieval_attribution.citations_for_entry(
            "default", ENTRY_ID, generation="gen_a"
        )
        == []
    )

    ref = knowledge_ref(ENTRY_ID, REV_A)
    _finish_turn(
        turn,
        "completed",
        AgentEvent(
            DONE,
            {
                "text": "answer",
                "sql": [],
                "citations": [{"ref": ref, "type": "knowledge"}],
            },
        ),
    )

    [citation] = retrieval_attribution.citations_for_entry(
        "default", ENTRY_ID, generation="gen_a"
    )
    assert citation["conversation_id"] == conversation
    assert citation["turn_id"] == turn
    assert citation["ref"] == ref
    assert citation["rev"] == REV_A


def test_reverse_citations_route_returns_answer_identity(initialized):
    from semantica_dataagent.app import app

    token, _ = initialized
    conversation, turn = _seed_turn()
    ref = _record_cited_answer(conversation, turn, "gen_a", REV_A)

    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        response = client.get(
            "/api/v1/knowledge-citations",
            params={"entry_id": ENTRY_ID, "generation": "gen_a", "rev": REV_A},
        )

    assert response.status_code == 200, response.text
    [item] = response.json()
    assert item["conversation_id"] == conversation
    assert item["turn_id"] == turn
    assert item["sequence"] == 1
    assert item["generation"] == "gen_a"
    assert item["ref"] == ref
    assert item["rev"] == REV_A

"""Automatic application review workflows at the REST and worker boundaries."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from test_approval_tiering import approval, propose

from semantica_dataagent.app import app
from semantica_dataagent.db import CorrectionProposal, ProjectAudit, sessions

review_env = approval

NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
PATH = "/api/v1/corrections/auto-apply"


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


def _applied(
    proposal_id, deadline, *, reviewed=False, project="default", build_delay=0
):
    opened_at = deadline - timedelta(days=7)
    applied_at = opened_at - timedelta(days=build_delay)
    state = {
        "status": "pending_review",
        "review_started_at": opened_at.isoformat(),
        "review_deadline": deadline.isoformat(),
        "write_locked": True,
    }
    report = {"auto_applied_at": applied_at.isoformat(), "auto_review": state}
    if reviewed:
        report["auto_review_ack"] = {"at": (deadline - timedelta(days=1)).isoformat()}
    with sessions().begin() as db:
        db.add(
            CorrectionProposal(
                id=proposal_id,
                project_id=project,
                owner_id="owner",
                target=f"concept:{proposal_id}",
                patch="",
                original="",
                diff="",
                reason="概念定义",
                approval_tier="auto",
                approval_origin="auto_l1",
                status="auto_applied",
                auto_applied=True,
                gate_report=json.dumps(report),
                created_at=applied_at,
            )
        )


def test_summary_filters_and_records_review(review_env, monkeypatch):
    from semantica_dataagent import auto_apply_review

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(auto_apply_review, "datetime", Clock)
    _, _, token = review_env
    _applied("pending", NOW + timedelta(days=1))
    _applied("reviewed", NOW + timedelta(days=1), reviewed=True)
    _applied("expired", NOW - timedelta(days=1))
    _applied("foreign", NOW + timedelta(days=1), project="foreign")
    client = TestClient(app)
    endpoint = f"{PATH}/summary"
    assert client.get(endpoint).status_code == 401
    for state in ("pending_review", "reviewed", "expired"):
        response = client.get(
            endpoint,
            params={"review_status": state, "auto_applied": True},
            headers=_headers(token),
        )
        assert response.status_code == 200
        assert [
            (item["proposal_id"], item["review_status"])
            for item in response.json()["items"]
        ] == [(state.removesuffix("_review"), state)]
    response = client.get(
        endpoint, params={"date": "2026-12-02"}, headers=_headers(token)
    )
    assert response.json()["counts"] == {
        "total": 2,
        "auto_applied": 2,
        "pending_review": 1,
        "reviewed": 1,
        "expired": 0,
    }
    review = client.post(f"{PATH}/pending/review", headers=_headers(token))
    assert review.status_code == 200
    assert review.json()["review_status"] == "reviewed"
    assert (
        client.post(f"{PATH}/pending/review", headers=_headers(token)).json()
        == review.json()
    )
    assert (
        client.post(f"{PATH}/expired/review", headers=_headers(token)).status_code
        == 409
    )
    assert (
        client.post(f"{PATH}/foreign/review", headers=_headers(token)).status_code
        == 404
    )
    with sessions()() as db:
        assert (
            json.loads(db.get(CorrectionProposal, "pending").gate_report)[
                "auto_review"
            ]["write_locked"]
            is True
        )


def test_default_quota_tightens_and_configured_recovery_restores(review_env):
    _, requester, token = review_env
    client = TestClient(app)
    endpoint = f"{PATH}/statistics"

    def stats():
        response = client.get(endpoint, headers=_headers(token))
        assert response.status_code == 200
        return response.json()

    assert stats()["quota"] == {
        "base_limit": 50,
        "effective_limit": 50,
        "tightened": False,
        "tightened_limit": 10,
        "low_rate": 0.5,
        "low_windows": 2,
        "recovery_rate": 0.8,
        "recovery_windows": 2,
    }
    from semantica_dataagent import auto_apply_review

    _applied("missed-first", NOW - timedelta(days=2))
    _applied("missed-second", NOW - timedelta(days=1))
    _applied("seen-second", NOW - timedelta(days=1), reviewed=True)
    _applied("also-missed", NOW - timedelta(days=1))
    auto_apply_review.run_once(NOW)
    assert stats()["quota"]["effective_limit"] == 10
    windows = auto_apply_review.statistics("default", NOW).windows
    assert [
        window.model_dump(mode="json") for window in windows if window.auto_applied
    ] == [
        {"date": "2026-12-06", "auto_applied": 1, "reviewed": 0, "rate": 0.0},
        {"date": "2026-12-07", "auto_applied": 3, "reviewed": 1, "rate": 1 / 3},
    ]
    for index in range(10):
        assert propose(requester, slug=f"quota_{index}")["auto_applied"]
    assert not propose(requester, slug="over_tightened")["auto_applied"]
    response = client.put(
        "/api/v1/settings",
        headers=_headers(token),
        json={"values": {"ontology_auto_apply_review_recovery_windows": "1"}},
    )
    assert response.status_code == 200, response.text
    response = client.put(
        "/api/v1/settings",
        headers=_headers(token),
        json={"values": {"ontology_auto_apply_review_recovery_rate": "0.4"}},
    )
    assert response.status_code == 422
    _applied("recovered", NOW, reviewed=True)
    auto_apply_review.run_once(NOW + timedelta(days=1))
    auto_apply_review.run_once(NOW + timedelta(days=1))
    assert stats()["quota"]["effective_limit"] == 50
    with sessions()() as db:
        actions = (
            db.query(ProjectAudit.action)
            .filter(ProjectAudit.action.like("auto_apply_quota_%"))
            .order_by(ProjectAudit.id)
            .all()
        )
    assert actions == [("auto_apply_quota_tightened",), ("auto_apply_quota_restored",)]


def test_notification_failure_is_retried_without_blocking_application(
    review_env, monkeypatch
):
    from semantica_dataagent import corrections

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(corrections, "datetime", Clock)
    _, requester, token = review_env
    client = TestClient(app)
    yesterday = NOW.date() - timedelta(days=1)
    response = client.get(
        f"{PATH}/summary", params={"date": yesterday}, headers=_headers(token)
    )
    assert response.status_code == 200
    from semantica_dataagent import auto_apply_review

    _applied("in-digest", NOW - timedelta(days=1) + timedelta(days=7), build_delay=3)
    response = client.get(
        f"{PATH}/summary", params={"date": yesterday}, headers=_headers(token)
    )
    assert [item["proposal_id"] for item in response.json()["items"]] == ["in-digest"]

    def unavailable(*args):
        raise RuntimeError("inbox unavailable")

    with monkeypatch.context() as fault:
        fault.setattr(auto_apply_review, "_deliver_notification", unavailable)
        auto_apply_review.run_once(NOW)
        assert propose(requester, slug="applied_during_failure")["auto_applied"]

    def notification():
        return client.get(
            f"{PATH}/summary", params={"date": yesterday}, headers=_headers(token)
        ).json()["notification"]

    assert notification() == {"status": "retrying", "failed_attempts": 1}
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(auto_apply_review.run_once, [NOW + timedelta(days=1)] * 2))
    assert notification() == {"status": "delivered", "failed_attempts": 1}
    with sessions()() as db:
        records = (
            db.query(ProjectAudit)
            .filter_by(action="auto_apply_daily_notification")
            .all()
        )
        assert sorted(json.loads(record.detail)["date"] for record in records) == [
            "2026-12-04",
            "2026-12-07",
            "2026-12-08",
        ]


def test_notification_stops_after_five_failures(review_env, monkeypatch):
    from semantica_dataagent import auto_apply_review

    _, _, token = review_env
    day = NOW.date() - timedelta(days=1)
    _applied("undeliverable", NOW + timedelta(days=6))

    def unavailable(*args):
        raise RuntimeError("inbox unavailable")

    with monkeypatch.context() as fault:
        fault.setattr(auto_apply_review, "_deliver_notification", unavailable)
        for attempt in range(7):
            auto_apply_review.run_once(NOW + timedelta(minutes=attempt * 5))
    auto_apply_review.run_once(NOW + timedelta(hours=1))
    response = TestClient(app).get(
        f"{PATH}/summary", params={"date": day}, headers=_headers(token)
    )
    assert response.status_code == 200
    assert response.json()["notification"] == {"status": "failed", "failed_attempts": 5}

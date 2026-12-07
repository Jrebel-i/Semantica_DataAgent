"""REST list contract checks for issue #713."""

import base64
import json

pytest_plugins = ["test_api"]

TABLES = "/api/v1/tables"
CORRECTIONS = "/api/v1/corrections"


def _summary(index: int) -> dict:
    database = f"db{index % 7:02d}"
    name = f"table_{index:04d}"
    return {
        "database": database,
        "name": name,
        "comment": f"合成表 {index}",
        "ref": f"table:{database}.{name}",
        "field_count": 25,
        "document_count": 1,
        "has_partition": index % 2 == 0,
    }


def _patch_tables(monkeypatch, rows):
    from semantica_dataagent import knowledge

    calls = []

    def describe(**kwargs):
        calls.append(kwargs)
        return rows

    monkeypatch.setattr(knowledge, "describe", describe)
    return calls


def test_tables_cursor_pagination_covers_fixed_1816_row_set(client, monkeypatch):
    http, token = client
    rows = [_summary(index) for index in range(1816)]
    _patch_tables(monkeypatch, rows)
    headers = {"Authorization": f"Bearer {token}"}

    first = http.get(
        TABLES,
        params={"view": "summary", "page_size": 100},
        headers=headers,
    )
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["total"] == 1816
    assert len(body["items"]) == 100
    assert body["next_cursor"]

    refs = [row["ref"] for row in body["items"]]
    cursor = body["next_cursor"]
    pages = 1
    while cursor:
        page = http.get(
            TABLES,
            params={
                "view": "summary",
                "page_size": 100,
                "cursor": cursor,
            },
            headers=headers,
        )
        assert page.status_code == 200, page.text
        body = page.json()
        refs.extend(row["ref"] for row in body["items"])
        cursor = body["next_cursor"]
        pages += 1

    assert pages == 19
    assert len(refs) == 1816
    assert len(set(refs)) == 1816
    expected = {row["ref"] for row in rows}
    assert set(refs) == expected


def test_tables_cursor_rejects_changed_scope_and_invalid_values(client, monkeypatch):
    http, token = client
    _patch_tables(monkeypatch, [_summary(index) for index in range(12)])
    headers = {"Authorization": f"Bearer {token}"}

    first = http.get(TABLES, params={"page_size": 5}, headers=headers)
    assert first.status_code == 200, first.text
    cursor = first.json()["next_cursor"]
    assert cursor

    repeated = http.get(
        TABLES, params={"page_size": 5, "cursor": cursor}, headers=headers
    )
    assert repeated.status_code == 200, repeated.text
    assert (
        repeated.json()
        == http.get(
            TABLES, params={"page_size": 5, "cursor": cursor}, headers=headers
        ).json()
    )

    raw = json.loads(
        base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    )
    raw["generation"] = "another-generation"
    forged = base64.urlsafe_b64encode(json.dumps(raw).encode()).decode().rstrip("=")
    assert (
        http.get(TABLES, params={"cursor": forged}, headers=headers).status_code == 422
    )

    changed = http.get(
        TABLES,
        params={"page_size": 5, "database": "db01", "cursor": cursor},
        headers=headers,
    )
    assert changed.status_code == 422
    assert "cursor" in changed.json()["detail"].lower()
    assert (
        http.get(TABLES, params={"cursor": "not-a-cursor"}, headers=headers).status_code
        == 422
    )


def test_tables_legacy_shape_exact_match_and_page_payload(client, monkeypatch):
    http, token = client
    rows = [_summary(index) for index in range(1816)]
    _patch_tables(monkeypatch, rows)
    headers = {"Authorization": f"Bearer {token}"}

    legacy = http.get(TABLES, params={"view": "summary"}, headers=headers)
    assert legacy.status_code == 200, legacy.text
    assert isinstance(legacy.json(), list)
    assert len(legacy.json()) == 1816

    page = http.get(
        TABLES,
        params={"view": "summary", "page_size": 100},
        headers=headers,
    )
    assert page.status_code == 200, page.text
    assert len(page.content) < len(legacy.content) / 10

    exact_rows = [
        {
            "database": "shop",
            "name": "orders",
            "comment": "",
            "ref": "table:shop.orders",
            "field_count": 1,
            "document_count": 0,
            "has_partition": False,
        },
        {
            "database": "shop",
            "name": "orders_archive",
            "comment": "",
            "ref": "table:shop.orders_archive",
            "field_count": 1,
            "document_count": 0,
            "has_partition": False,
        },
    ]
    _patch_tables(monkeypatch, exact_rows)
    fuzzy = http.get(TABLES, params={"search": "orders"}, headers=headers)
    assert [row["name"] for row in fuzzy.json()] == ["orders", "orders_archive"]
    exact = http.get(
        TABLES,
        params={"search": "orders", "exact": "true", "page_size": 10},
        headers=headers,
    )
    assert exact.status_code == 200, exact.text
    assert [row["name"] for row in exact.json()["items"]] == ["orders"]


def _seed_corrections(statuses):
    from semantica_dataagent.db import CorrectionProposal, sessions

    with sessions().begin() as db:
        for index, status in enumerate(statuses):
            db.add(
                CorrectionProposal(
                    id=f"proposal-{index}",
                    project_id="default",
                    owner_id="owner",
                    target=f"document:metrics/{index}.md",
                    patch="new",
                    original="old",
                    diff="--- a\n+++ b\n",
                    reason="test",
                    status=status,
                )
            )


def test_corrections_status_filter_accepts_real_states_and_empty_results(client):
    http, token = client
    _seed_corrections(["pending", "approved", "auto_applied", "rejected", "stale"])
    headers = {"Authorization": f"Bearer {token}"}

    pending = http.get(CORRECTIONS, params={"status": "pending"}, headers=headers)
    assert pending.status_code == 200, pending.text
    assert [row["status"] for row in pending.json()] == ["pending"]

    approved = http.get(CORRECTIONS, params={"status": "approved"}, headers=headers)
    assert approved.status_code == 200, approved.text
    assert [row["status"] for row in approved.json()] == ["approved"]

    empty = http.get(CORRECTIONS, params={"status": "reverted"}, headers=headers)
    assert empty.status_code == 200, empty.text
    assert empty.json() == []

    assert (
        http.get(CORRECTIONS, params={"status": "bogus"}, headers=headers).status_code
        == 422
    )
    unfiltered = http.get(CORRECTIONS, headers=headers)
    assert unfiltered.status_code == 200
    assert len(unfiltered.json()) == 5

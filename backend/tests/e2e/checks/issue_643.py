"""Check generated provenance and upload recovery against the published stores."""

import base64
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import yaml
from checks.issue_423 import _build
from checks.issue_426 import _current_generation
from neo4j import GraphDatabase

from semantica_dataagent import discovery_doc_source, upload_extraction
from semantica_dataagent.db import sessions
from semantica_dataagent.permissions import authorize_background_initiator

CATEGORY = "issue-643"
DERIVED_PATH = "overrides/semantic_overrides/metrics.md"
COPY = f"knowledge/{CATEGORY}/copy.md"
EDIT = f"knowledge/{CATEGORY}/{DERIVED_PATH}"


def _upload(ctx, files, *, category=CATEGORY):
    response = ctx.rest.post(
        "/api/v1/source/upload",
        json={
            "category": category,
            "files": [
                {
                    "path": name,
                    "content_base64": base64.b64encode(content.encode()).decode(),
                }
                for name, content in files.items()
            ],
        },
    )
    response.raise_for_status()
    return response.json()


def _paths(ctx):
    response = ctx.rest.get("/api/v1/documents/extraction-jobs")
    response.raise_for_status()
    return {
        job["doc_path"]
        for job in response.json()
        if job["doc_path"].startswith(f"knowledge/{CATEGORY}/")
    }


def check_generated_upload_and_recovery(ctx):
    assert ctx.source_dir.is_relative_to(ctx.config.scratch)
    response = ctx.rest.put(
        "/api/v1/projects/default/auto-build", json={"enabled": False}
    )
    response.raise_for_status()

    (ctx.source_dir / "concepts.json").write_text(
        json.dumps([{"ref": "concept:issue-643-orders", "name": "订单"}]),
        encoding="utf-8",
    )
    overrides = ctx.source_dir / "overrides" / "semantic_overrides.yaml"
    overrides.parent.mkdir(exist_ok=True)
    overrides.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "metrics": {
                    "issue-643-count": {
                        "name": "订单数量",
                        "expression": "COUNT(id)",
                        "dialect": "doris",
                        "table": "shop.orders",
                        "concept_ref": "issue-643-orders",
                    }
                },
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    first = _build(ctx, "full")
    with GraphDatabase.driver(
        ctx.config.neo4j_uri, auth=(ctx.config.neo4j_user, ctx.runtime.password)
    ) as graph:
        rows, _, _ = graph.execute_query(
            """MATCH (d:SDADocument {generation:$generation, path:$path, generated:true})
               RETURN d.content AS content, d.source_key AS source_key""",
            generation=_current_generation(ctx),
            path=DERIVED_PATH,
        )
        indexes, _, _ = graph.execute_query(
            """MATCH (d:SDADocument {generation:$generation, path:'index.md', generated:true})
               RETURN d.category AS category, d.content AS content
               ORDER BY category LIMIT 1""",
            generation=_current_generation(ctx),
        )
    (index,) = indexes
    (row,) = rows
    contents = row["content"]
    with closing(sqlite3.connect(ctx.runtime.db_path)) as db:
        (manifest,) = db.execute(
            "SELECT generated_origin_manifest FROM builds WHERE id = ?", (first["id"],)
        ).fetchone()
    (origin,) = [
        origin
        for origin in json.loads(manifest)["origins"]
        if origin["source_key"] == row["source_key"]
    ]
    assert origin["origin_kind"] == "semantic_override"
    assert origin["derived_path"] == DERIVED_PATH
    assert origin["version"] == first["id"]

    # Exercise the upgrade path using a real published graph with a pre-0077 build row.
    with closing(sqlite3.connect(ctx.runtime.db_path)) as db, db:
        db.execute(
            "UPDATE builds SET generated_origin_manifest = NULL WHERE id = ?",
            (first["id"],),
        )
    index_copy = _upload(
        ctx, {"index-copy.md": index["content"]}, category=index["category"]
    )
    index_path = f"knowledge/{index['category']}/index-copy.md"
    assert index_copy["skipped_generated"] == [index_path]
    assert not (ctx.source_dir / index_path).exists()

    copied = _upload(ctx, {"copy.md": contents.replace("\n", "\r\n")})
    assert copied["skipped_generated"] == [COPY], copied
    assert copied["message"] == "派生附件已跳过", copied
    assert copied["commit"] is None
    assert not (ctx.source_dir / COPY).exists()
    assert not _paths(ctx)
    _upload(ctx, {"metrics.md": "# 人工文档\n不同的字节\n"})
    assert _paths(ctx) == {f"knowledge/{CATEGORY}/metrics.md"}

    with closing(sqlite3.connect(ctx.runtime.db_path)) as db, db:
        db.execute("""
            CREATE TRIGGER issue_643_registration_failure
            BEFORE INSERT ON document_extraction_jobs
            BEGIN SELECT RAISE(ABORT, 'issue-643 registration failure'); END
        """)
    try:
        mixed = _upload(
            ctx, {"second-copy.md": contents, DERIVED_PATH: contents + "\n人工修订。"}
        )
        assert mixed["skipped_generated"] == [f"knowledge/{CATEGORY}/second-copy.md"]
        assert EDIT not in _paths(ctx)
        journal = ctx.source_dir / ".git" / "dataagent-document-extraction.json"
        assert set(json.loads(journal.read_text())["documents"]) == {EDIT}
    finally:
        with closing(sqlite3.connect(ctx.runtime.db_path)) as db, db:
            db.execute("DROP TRIGGER issue_643_registration_failure")

    server = ctx.runtime.server
    assert server is not None
    environment = dict(
        item.split(b"=", 1)
        for item in Path(f"/proc/{server.pid}/environ").read_bytes().split(b"\0")
        if b"=" in item
    )
    with patch.dict(
        os.environ,
        {
            "DATAAGENT_DB_PATH": str(ctx.runtime.db_path),
            "DATAAGENT_ENCRYPTION_KEY": os.fsdecode(
                environment[b"DATAAGENT_ENCRYPTION_KEY"]
            ),
        },
    ):
        upload_extraction.reconcile_project("default")
        upload_extraction.reconcile_project("default")
        expected_jobs = {f"knowledge/{CATEGORY}/metrics.md", EDIT}
        assert _paths(ctx) == expected_jobs
        # Files can also arrive through Git or a source adapter, bypassing upload.
        (ctx.source_dir / COPY).write_bytes(contents.replace("\n", "\r\n").encode())
        _build(ctx, "full")
        assert _paths(ctx) == expected_jobs

        me = ctx.rest.get("/api/v1/me")
        me.raise_for_status()
        with sessions()() as db:
            requester = authorize_background_initiator(
                db,
                user_id=me.json()["user_id"],
                permission="knowledge.edit",
                project_id="default",
            )
        seen = []

        def model(payload):
            seen.extend(payload["evidence_locations"])
            return {"proposals": []}

        def reconcile(**kwargs):
            return discovery_doc_source.run_document_source(
                "default",
                "issue-643",
                requester,
                {"doc_source_categories": [CATEGORY]},
                [],
                llm_fn=model,
                **kwargs,
            )

        assert reconcile(doc_path=COPY).counts["doc_chunks_selected"]["count"] == 0
        assert reconcile(doc_path=EDIT).counts["doc_chunks_selected"]["count"] > 0
        seen.clear()
        assert reconcile().counts["doc_chunks_selected"]["count"] > 0
        assert {item["doc_ref"] for item in seen} == {
            f"document:{CATEGORY}/{DERIVED_PATH}"
        }
        seen.clear()
        assert reconcile(sweep=True).counts["doc_chunks_selected"]["count"] > 0
        assert {item["doc_ref"] for item in seen} == {
            f"document:{CATEGORY}/{DERIVED_PATH}"
        }

"""Run the #772 migration matrix with harness.py and a disposable source.

Prepare the source with `python tests/e2e/checks/issue_772.py --prepare DIR`.
Set DATAAGENT_PROJECTS_ROOT to a disposable scratch directory. Use the harness
test endpoints, --generation-prefix i772_, and --no-builtin-checks.
"""

import argparse
import hmac
import json
import os
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

PROJECT = "/api/v1/projects/default"
ACTIVE = f"{PROJECT}/migration-snapshot"
SOURCE_STATUS = f"{PROJECT}/source-status"
TERM = "settlingalpha"
FACT = "settlingalpha counts paid orders on the settlement date."
RETIRED = "settlingalpha includes orders cancelled before payment."
A_SOURCE = "document:A/shop.orders.md"
B_SOURCE = "document:B/shop.orders.md"
A_PROJECTION = "document:A/derived/shop.orders.md"
B_PROJECTION = "document:B/derived/shop.orders.md"
DELETE_PATH = "knowledge/B/delete-me.md"
MODEL = "issue-772-scripted"


def _git(path, *args):
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Issue 772",
        "GIT_AUTHOR_EMAIL": "issue-772@example.invalid",
        "GIT_COMMITTER_NAME": "Issue 772",
        "GIT_COMMITTER_EMAIL": "issue-772@example.invalid",
    }
    return subprocess.check_output(
        ["git", "-C", str(path), *args], env=env, text=True
    ).strip()


def _commit(path, message):
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", message)
    return _git(path, "rev-parse", "HEAD")


def _prepare(source):
    source.mkdir()
    sample = Path(__file__).resolve().parents[4] / "samples" / "demo"
    for file in sample.glob("*.json"):
        shutil.copyfile(file, source / file.name)
    documents = {
        "A/shop.orders.md": f"# {TERM} shop.orders\n\n{FACT}\n\n{RETIRED}\n",
        "B/shop.orders.md": f"# {TERM} shop.orders\n\n{TERM} control source for shop.orders.\n",
        "B/customers.md": "# customers\n\nshop.customers account classifications.\n",
        "B/products.md": "# products\n\nshop.products inventory classifications.\n",
        "B/payments.md": "# payments\n\nshop.payments payment channels.\n",
        "B/delete-me.md": "# Unattached handwritten note\n\nManual review diary.\n",
    }
    for name, content in documents.items():
        file = source / "knowledge" / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")
    projections = [
        {
            "category": category,
            "path": "derived/shop.orders.md",
            "content": f"# {TERM} structured projection {category}\n\n{FACT}",
            "generated": True,
        }
        for category in ("A", "B")
    ]
    (source / "documents.json").write_text(json.dumps(projections), encoding="utf-8")
    from semantica_dataagent.markdown import section_instances

    evidence = []
    for ref, content in [
        (A_SOURCE, documents["A/shop.orders.md"]),
        (B_PROJECTION, projections[1]["content"]),
    ]:
        (section,) = section_instances(ref, content)
        evidence.append(
            {
                "attribute": "description",
                "doc_ref": ref,
                "section_ref": section.ref,
                "section_path": section.section_path,
                "anchor_sha256": section.anchor_sha256,
                "line_start": section.line_start,
                "line_end": section.line_end,
            }
        )
    (source / "concepts.json").write_text(
        json.dumps(
            [
                {
                    "ref": f"concept:{TERM}",
                    "name": TERM,
                    "description": FACT,
                    "evidence": evidence,
                }
            ]
        ),
        encoding="utf-8",
    )
    _git(source, "init", "-q")
    _commit(source, "准备验收来源")


def _expect(response, status=200):
    assert response.status_code == status, (
        response.request.method,
        response.request.url.path,
        response.status_code,
        response.text[:800],
    )
    return response.json() if response.content else None


def _rows(ctx, sql, *params):
    with closing(
        sqlite3.connect(ctx.runtime.db_path.as_uri() + "?mode=ro", uri=True)
    ) as db:
        return db.execute(sql, params).fetchall()


def _states(ctx):
    rows = _rows(
        ctx,
        "SELECT value FROM project_settings WHERE project_id='default' AND key='migration_category_state'",
    )
    return json.loads(rows[0][0]) if rows else {}


def _source_status(ctx, state, **expected):
    data = _expect(ctx.rest.get(SOURCE_STATUS))
    assert data["state"] == state, data
    serving = expected.pop("serving_generation", None)
    if serving is not None:
        rows = _expect(ctx.rest.get("/api/v1/generations"))["generations"]
        assert [row["name"] for row in rows if row["current"]] == [serving], rows
    assert {key: data[key] for key in expected} == expected, data
    ctx.logger.line(f"§7.17/24 source-status {state}: {data}")
    return data


def _switch(ctx, generation, status=200):
    return _expect(ctx.rest.post(f"/api/v1/generations/{generation}/switch"), status)


def _snapshot_status(ctx, path):
    return _expect(ctx.rest.get(path + "/status"))


def _freeze(ctx, category, commit, generation):
    result = _expect(
        ctx.rest.post(
            f"{PROJECT}/category-freezes/{category}/freeze",
            json={"source_commit": commit},
        )
    )
    assert (
        result["state"] == "frozen" and result["build"]["generation"] == generation
    ), result
    snapshot = _expect(ctx.rest.get(ACTIVE))["snapshot_id"]
    assert snapshot
    return f"/api/v1/migrations/{snapshot}"


def _scan(ctx, path, *, restart=False):
    progress = _snapshot_status(ctx, path)
    page = progress["next_page"] or 0
    body = {"run_id": progress["run_id"], "page": page, "restart": restart}
    while True:
        result = _expect(ctx.rest.post(path + "/scan", json=body))
        if result["next_page"] is None:
            return result
        body = {"run_id": result["run_id"], "page": result["next_page"]}


@contextmanager
def _model(ctx):
    control = {"fail": False, "omit_retired": False}

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            payload = json.loads(request["messages"][-1]["content"])
            proposals = []
            for index, (chunk, location) in enumerate(
                zip(payload["chunks"], payload["evidence_locations"], strict=True)
            ):
                if FACT in chunk:
                    proposals.append(
                        {
                            "action": "noop",
                            "chunk_index": index,
                            **location,
                            "statement": FACT,
                            "target": f"concept:{TERM}",
                            "definition_quote": FACT,
                            "definition_attribute": "description",
                        }
                    )
                if RETIRED in chunk and not control["omit_retired"]:
                    proposals.append(
                        {
                            "action": "defer",
                            "chunk_index": index,
                            **location,
                            "statement": RETIRED,
                        }
                    )
            output = {"coverage_complete": not control["fail"], "proposals": proposals}
            response = {"choices": [{"message": {"content": json.dumps(output)}}]}
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(response).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            provider = _expect(
                ctx.rest.post(
                    "/api/v1/providers",
                    json={
                        "name": MODEL,
                        "type": "openai-completions",
                        "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                        "api_key": "test",
                        "models": [MODEL],
                    },
                ),
                201,
            )
            _expect(
                ctx.rest.put(
                    "/api/v1/settings",
                    json={
                        "values": {
                            "assistant_provider_id": provider["id"],
                            "assistant_model": MODEL,
                        }
                    },
                )
            )
            yield control
        finally:
            server.shutdown()
            thread.join()


def _questions(ctx):
    projects = Path(os.environ["DATAAGENT_PROJECTS_ROOT"]).resolve()
    from semantica_dataagent.project_context import eval_questions_path

    with _local_database(ctx):
        path = eval_questions_path("default")
    assert path.is_relative_to(projects), path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "questions": [
                    {
                        "id": term,
                        "question": term,
                        "category": category,
                        "answer_confirmed": True,
                    }
                    for term, category in [
                        (TERM, "A"),
                        ("customers", "B"),
                        ("products", "B"),
                        ("payments", "B"),
                    ]
                ]
            }
        ),
        encoding="utf-8",
    )


def _refs(hits):
    return [hit["ref"] for hit in hits]


def _search(ctx, term=TERM):
    return _expect(ctx.rest.get("/api/v1/search", params={"query": term, "top_k": 5}))


def _doc(ctx, ref, *, token=None, section=None, status=200):
    params = {"doc_id": ref}
    if section:
        params["section_ref"] = section
    response = ctx.rest.get(
        "/api/v1/document",
        params=params,
        headers={"X-Dataagent-Evidence": token} if token else {},
    )
    return _expect(response, status)


def _visibility(ctx, serving, commit):
    # B has source documents but no semantic obligations in the scripted model.
    with _model(ctx):
        path = _freeze(ctx, "B", commit, serving)
        _scan(ctx, path)
        _expect(
            ctx.rest.post(
                path + "/adjudications",
                json={
                    "kind": "empty_category",
                    "category": "B",
                    "reason": "对照类没有待兑现义务",
                },
            ),
            201,
        )
    _expect(ctx.rest.post(path + "/adopt", json={"category": "B"}))
    _expect(ctx.rest.post(f"{PROJECT}/category-freezes/B/unfreeze"))
    before = _states(ctx)
    assert before["B"]["state"] == "adopted", before

    # Evaluation on the pointer must leave B adopted despite its lost admission.
    with _evaluation(ctx, None, "search_knowledge") as (session, _):
        result = session.call_tool("search_knowledge", {"query": TERM, "scope": "all"})
        assert not result.isError, result.structuredContent
    assert _states(ctx) == before
    refs = set(_refs(_expect(ctx.rest.get("/api/v1/tables/shop/orders"))["documents"]))
    assert refs == {B_SOURCE, B_PROJECTION, A_PROJECTION}, refs
    states = _states(ctx)
    assert states["A"]["state"] == "adopted" and states["B"]["state"] == "degraded", (
        states
    )
    _doc(ctx, A_SOURCE, status=404)
    assert TERM in _doc(ctx, B_SOURCE)["content"]
    for category in ("A", "B"):
        source = _expect(
            ctx.rest.get(
                "/api/v1/source/file",
                params={"path": f"knowledge/{category}/shop.orders.md"},
            )
        )
        assert TERM in source["content"]
    ctx.logger.line(
        "§7.7/9/10/18/25 A source hidden, B degraded and readable, both projections retained"
    )
    return path


@contextmanager
def _local_database(ctx):
    prior = os.environ.get("DATAAGENT_DB_PATH")
    os.environ["DATAAGENT_DB_PATH"] = str(ctx.runtime.db_path)
    try:
        yield
    finally:
        if prior is None:
            os.environ.pop("DATAAGENT_DB_PATH")
        else:
            os.environ["DATAAGENT_DB_PATH"] = prior


@contextmanager
def _evaluation(ctx, generation, *tools):
    from semantica_dataagent.mcp_context import (
        issue_eval_credential,
        unregister_eval_token,
    )

    with _local_database(ctx):
        token, credential = issue_eval_credential(
            "default", generation=generation, allowed_tools=tools
        )
        try:
            session = ctx.open_mcp(token)
            try:
                yield session, credential.id
            finally:
                session.close()
        finally:
            unregister_eval_token(credential.id)


def _evidence_pointer(hits):
    concept = next(hit for hit in hits if hit["ref"] == f"concept:{TERM}")
    pointers = concept["evidence"]
    assert all(row["doc_ref"] != A_SOURCE for row in pointers), _refs(hits)
    (pointer,) = [row for row in pointers if row["doc_ref"] == B_PROJECTION]
    assert pointer["evidence_token"], pointer["doc_ref"]
    return pointer


def _assert_evaluation_signature(ctx, pointer, serving, credential_id):
    service_environment = Path(f"/proc/{ctx.runtime.server.pid}/environ").read_bytes()
    signing_root = next(
        value.partition(b"=")[2]
        for value in service_environment.split(b"\0")
        if value.startswith(b"DATAAGENT_ENCRYPTION_KEY=")
    )
    key = hmac.digest(
        signing_root, b"dataagent/retrieval-evidence/signing-key/v1", "sha256"
    )
    expiry, signature = pointer["evidence_token"].split(".")
    identity = [
        "retrieval-evidence-v2",
        "default",
        serving,
        f"eval:{credential_id}",
        pointer["doc_ref"],
        pointer["section_ref"],
    ]
    for purpose, matches in [("evaluation", True), ("runtime", False)]:
        payload = json.dumps(
            [*identity, purpose, int(expiry)], separators=(",", ":")
        ).encode()
        assert (
            hmac.compare_digest(hmac.digest(key, payload, "sha256").hex(), signature)
            is matches
        )


def _candidate_evidence(ctx, serving, generation):
    from harness import _tool_value

    before = _states(ctx)
    with _evaluation(ctx, generation, "search_knowledge", "read_document") as (
        session,
        _,
    ):
        result = session.call_tool(
            "search_knowledge", {"query": TERM, "scope": "all", "top_k": 30}
        )
        assert not result.isError, result.structuredContent
        refs = _refs(_tool_value(result))
        assert any(ref.startswith(A_SOURCE) for ref in refs), refs
        missing = session.call_tool(
            "read_document", {"doc_id": "document:B/delete-me.md"}
        )
        assert missing.isError, "candidate still exposes the deleted document"
    assert _doc(ctx, "document:B/delete-me.md")["content"].startswith("# Unattached")
    assert _states(ctx) == before
    ctx.logger.line(
        f"§7.18 bound candidate sees A source and deleted document is absent: {generation}"
    )

    # A's admission on the serving snapshot makes signed references available.
    args = {"query": TERM, "scope": "concepts"}
    runtime = _evidence_pointer(ctx.mcp_call("search_knowledge", args))
    assert (
        FACT
        in _doc(
            ctx,
            runtime["doc_ref"],
            token=runtime["evidence_token"],
            section=runtime["section_ref"],
        )["content"]
    )
    with _evaluation(ctx, serving, "search_knowledge", "read_document") as (
        session,
        credential_id,
    ):
        result = session.call_tool("search_knowledge", args)
        assert not result.isError, result.structuredContent
        evaluation = _evidence_pointer(_tool_value(result))
        _assert_evaluation_signature(ctx, evaluation, serving, credential_id)
        response = session.call_tool(
            "read_document",
            {
                "doc_id": evaluation["doc_ref"],
                "section_ref": evaluation["section_ref"],
                "evidence_token": evaluation["evidence_token"],
            },
        )
        assert not response.isError and FACT in _tool_value(response)["content"]
        _reject_evaluation_rest(ctx, evaluation)
    assert _states(ctx) == before
    ctx.logger.line(
        "§7.18 evaluation v2 signature verified for evaluation only; MCP 200, REST 403"
    )
    return evaluation


def _reject_evaluation_rest(ctx, pointer):
    _doc(
        ctx,
        pointer["doc_ref"],
        token=pointer["evidence_token"],
        section=pointer["section_ref"],
        status=403,
    )


def _deletions(ctx, build):
    return _rows(
        ctx,
        """SELECT doc_path, change_type FROM document_extraction_jobs
                         WHERE build_id=? AND change_type='D' ORDER BY doc_path""",
        build["id"],
    )


def _freeze_and_settle(ctx, commit, serving, control):
    path = _freeze(ctx, "A", commit, serving)
    initial = _snapshot_status(ctx, path)
    control["fail"] = True
    _expect(
        ctx.rest.post(
            path + "/scan",
            json={
                "run_id": initial["run_id"],
                "page": 0,
            },
        ),
        503,
    )
    failed = _snapshot_status(ctx, path)
    assert (
        failed["next_page"] == 0
        and failed["categories"][0]["input"]["by_scan_state"]["failed"]
    ), failed
    control["fail"] = False
    _scan(ctx, path)
    obligations = _expect(ctx.rest.get(path + "/obligations"))
    pending = {row["statement"]: row for row in obligations}
    assert set(pending) == {FACT, RETIRED}, obligations
    assert pending[FACT]["can_confirm"] and pending[RETIRED]["status"] == "unsettled", (
        obligations
    )
    review = {
        "doc_ref": A_SOURCE,
        "obligation_key": pending[FACT]["obligation_key"],
        "conclusion": "confirmed",
        "evidence": "核对在服结构化定义与原文",
    }
    confirmed = _expect(ctx.rest.post(path + "/reviews", json=review))
    assert confirmed["review"]["conclusion"] == "confirmed", confirmed

    control["omit_retired"] = True
    for _ in range(2):
        _scan(ctx, path, restart=True)
        status = _snapshot_status(ctx, path)["categories"][0]
        assert (
            status["effective"]["unexpressed"] == 1 and not status["status"]["admitted"]
        ), status
    ruling = _expect(
        ctx.rest.post(
            path + "/adjudications",
            json={
                "kind": "revoked",
                "category": "A",
                "doc_ref": A_SOURCE,
                "obligation_key": pending[RETIRED]["obligation_key"],
                "reason": "旧规则经复核已撤回",
            },
        ),
        201,
    )
    assert ruling["effective"], ruling
    settled = _snapshot_status(ctx, path)
    assert settled["overall"] == "admitted", settled
    assert settled["categories"][0]["obligations"] == {
        "total": 2,
        "settled": 2,
        "unsettled": 0,
    }, settled
    _expect(
        ctx.rest.post(
            path + "/reviews",
            json={
                **review,
                "obligation_key": pending[RETIRED]["obligation_key"],
            },
        ),
        409,
    )
    control["omit_retired"] = False
    _scan(ctx, path, restart=True)
    obligations = _expect(ctx.rest.get(path + "/obligations"))
    bound = next(
        row
        for row in obligations
        if row["obligation_key"] == pending[RETIRED]["obligation_key"]
    )
    status = _snapshot_status(ctx, path)
    assert bound["resolved_by"] == ruling["id"] and bound["status"] == "adjudicated", (
        bound
    )
    assert status["overall"] == "admitted", status
    assert status["categories"][0]["status"]["all_settled"], status
    ctx.logger.line(
        f"§7.1/4/5/13 real storage freeze, failed page retry, review, ruling and admission: {path}"
    )
    return path


def _preview_and_adopt(ctx, path, serving):
    _questions(ctx)
    before = _states(ctx)
    data = _expect(ctx.rest.get(path + "/preview-adopt", params={"category": "A"}))
    assert data["generation"] == serving and data["review_note"] is None, data
    (target,) = data["target_questions"]
    controls = data["non_target_questions"]
    assert target["source"] == "confirmed" and len(controls) == 3, data
    assert any(ref.startswith(A_SOURCE) for ref in _refs(target["current"])), target
    assert all(not ref.startswith(A_SOURCE) for ref in _refs(target["proposed"])), (
        target
    )
    assert all("evidence_token" not in json.dumps(row) for row in [target, *controls])
    for case in [target, *controls]:
        assert len(case["current"]) == len(case["proposed"]) == 5, case
        assert _refs(_search(ctx, case["question"])) == _refs(case["current"]), case
    assert _states(ctx) == before
    _source_status(ctx, "effective", serving_generation=serving)
    _expect(ctx.rest.post(path + "/adopt", json={"category": "A"}))
    assert _states(ctx)["A"]["state"] == "adopted"
    for case in [target, *controls]:
        assert _refs(_search(ctx, case["question"])) == _refs(case["proposed"]), case
    ctx.logger.line(
        "§7.23 preview and adopt: one confirmed target, three controls, five results each"
    )


def check_migration_matrix(ctx):
    """Run the public migration path up to the candidate snapshot boundary."""
    from checks.issue_423 import _build

    assert ctx.source_dir.is_relative_to(ctx.config.scratch)
    assert ctx.config.generation.startswith("i772_") and ctx.generation.startswith(
        ctx.config.generation
    )
    serving = ctx.generation
    commit = _git(ctx.source_dir, "rev-parse", "HEAD")
    _expect(ctx.rest.put(f"{PROJECT}/auto-build", json={"enabled": False}))
    _expect(
        ctx.rest.put("/api/v1/settings", json={"values": {"generation_retention": "8"}})
    )
    _source_status(ctx, "effective", serving_commit=commit, serving_generation=serving)
    with _model(ctx) as control:
        path = _freeze_and_settle(ctx, commit, serving, control)
        _preview_and_adopt(ctx, path, serving)
    path = _visibility(ctx, serving, commit)

    same_commit = _build(ctx, "full")
    _source_status(
        ctx,
        "effective",
        serving_commit=commit,
        candidate_commit=commit,
        candidate_pending=True,
    )
    _expect(
        ctx.rest.post(f"/api/v1/generations/{same_commit['generation']}/abandon"), 204
    )
    _source_status(
        ctx,
        "effective",
        serving_commit=commit,
        candidate_commit=None,
        candidate_pending=False,
    )
    _switch(ctx, same_commit["generation"], 409)
    _expect(ctx.rest.post(f"/api/v1/generations/{serving}/abandon"), 409)

    extra = ctx.source_dir / "knowledge/B/intermediate.md"
    extra.write_text("# Intermediate candidate only\n", encoding="utf-8")
    middle_commit = _commit(ctx.source_dir, "构建中间候选")
    middle = _build(ctx, "full")
    _source_status(
        ctx,
        "candidate_ready",
        candidate_commit=middle_commit,
        serving_generation=serving,
    )
    extra.unlink()
    deleted = ctx.source_dir / DELETE_PATH
    original = deleted.read_bytes()
    deleted.unlink()
    deletion_commit = _commit(ctx.source_dir, "删除手写验收文档")
    deletion = _build(ctx, "full")
    _source_status(
        ctx,
        "candidate_ready",
        serving_generation=serving,
        serving_commit=commit,
        candidate_commit=deletion_commit,
        candidate_pending=True,
    )
    assert not _deletions(ctx, deletion)
    evaluation = _candidate_evidence(ctx, serving, deletion["generation"])
    _switch(ctx, deletion["generation"], 409)
    _source_status(ctx, "candidate_ready", serving_generation=serving)
    active = _expect(ctx.rest.get(ACTIVE))
    assert active["snapshot_id"] == path.rsplit("/", 1)[1], active
    assert _snapshot_status(ctx, path)["generation"] == serving
    _expect(
        ctx.rest.post(
            f"{PROJECT}/category-freezes/A/freeze",
            json={
                "source_commit": deletion_commit,
                "generation": deletion["generation"],
            },
        ),
        422,
    )
    ctx.logger.line(
        "§7 candidate snapshot contract: #796, explicit candidate rejected, pointer unchanged"
    )
    _expect(ctx.rest.post("/api/v1/migrations/categories/B/release"))
    _expect(ctx.rest.post("/api/v1/migrations/categories/A/release"))
    assert _states(ctx).get("A", {}).get("state", "pending") == "pending"
    _switch(ctx, deletion["generation"])
    assert _deletions(ctx, deletion) == [(DELETE_PATH, "D")]
    assert not _deletions(ctx, middle)
    _reject_evaluation_rest(ctx, evaluation)
    _source_status(
        ctx,
        "effective",
        serving_generation=deletion["generation"],
        serving_commit=deletion_commit,
    )
    _switch(ctx, serving)
    _source_status(
        ctx,
        "pending",
        serving_generation=serving,
        serving_commit=commit,
        candidate_pending=False,
    )
    assert _doc(ctx, "document:B/delete-me.md")["content"].startswith("# Unattached")
    _reject_evaluation_rest(ctx, evaluation)
    deleted.write_bytes(original)
    restore_commit = _commit(ctx.source_dir, "恢复手写验收文档")
    _expect(
        ctx.rest.put("/api/v1/settings", json={"values": {"generation_retention": "2"}})
    )
    restored = _build(ctx, "full")
    _source_status(
        ctx,
        "effective",
        serving_generation=restored["generation"],
        serving_commit=restore_commit,
    )
    keep = {restored["generation"], deletion["generation"]}
    deadline = time.monotonic() + ctx.config.build_timeout
    while True:
        generations = _expect(ctx.rest.get("/api/v1/generations"))["generations"]
        assert _rows(
            ctx,
            "SELECT COUNT(*) FROM knowledge_generations WHERE name=?",
            restored["generation"],
        ) == [(1,)]
        names = {row["name"] for row in generations}
        assert keep <= names, generations
        if names == keep and _rows(
            ctx, "SELECT COUNT(*) FROM knowledge_generations"
        ) == [(2,)]:
            break
        assert time.monotonic() < deadline, generations
        time.sleep(ctx.config.poll_interval)
    assert _doc(ctx, "document:B/delete-me.md")["content"].startswith("# Unattached")
    ctx.logger.line(
        "§7.12/17/19 release, skip middle, delete, rollback, restore and prune"
    )
    return {
        "serving": serving,
        "deletion_generation": deletion["generation"],
        "depends_on": 796,
    }


def check_source_status_faults(ctx):
    """Exercise unknown, building and failed through the source-status API."""
    prefix = ctx.config.generation
    assert prefix.startswith("i772_") and ctx.source_dir.is_relative_to(
        ctx.config.scratch
    )
    project = _expect(
        ctx.rest.post(
            "/api/v1/projects",
            json={
                "name": prefix + "_empty",
                "type": "warehouse",
            },
        ),
        201,
    )
    empty = _expect(ctx.rest.get(f"/api/v1/projects/{project['id']}/source-status"))
    assert empty["state"] == "unknown" and empty["serving_commit"] is None, empty
    ctx.logger.line("§7.24 source-status unknown on a project with no builds")
    serving = _expect(ctx.rest.get(SOURCE_STATUS))["serving_commit"]
    assert serving
    source = ctx.source_dir / "tables.json"
    original = source.read_bytes()
    source.write_text("{invalid JSON", encoding="utf-8")
    _commit(ctx.source_dir, "注入不可解析的源文件")
    try:
        build_id = _expect(
            ctx.rest.post("/api/v1/builds", json={"build_type": "full"}), 202
        )["id"]
        building = _source_status(ctx, "building", serving_commit=serving)
        assert building["last_build_id"] == build_id, building
        deadline = time.monotonic() + ctx.config.build_timeout
        while True:
            status = _expect(ctx.rest.get(SOURCE_STATUS))
            if status["state"] == "failed":
                break
            assert status["state"] == "building" and time.monotonic() < deadline, status
            time.sleep(ctx.config.poll_interval)
        assert (
            status["last_build_id"] == build_id and status["serving_commit"] == serving
        ), status
        assert "tables.json" in status["error"], status
        ctx.logger.line(
            f"§7.24 source-status failed with error, old serving commit unchanged: build {build_id}"
        )
    finally:
        source.write_bytes(original)
        _commit(ctx.source_dir, "撤销源文件故障注入")
    return {"states": ["unknown", "building", "failed"], "failed_build": build_id}


def check_no_unit_uniqueness(ctx):
    """Verify SQLite rejects duplicate no_unit input identities and roll back the probe."""
    assert ctx.config.generation.startswith("i772_")
    (snapshot,) = _rows(
        ctx,
        "SELECT snapshot_id FROM migration_manifests ORDER BY snapshot_at_ns LIMIT 1",
    )
    with closing(sqlite3.connect(ctx.runtime.db_path)) as db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE")
        try:
            insert = """INSERT INTO migration_units (
                project_id, snapshot_id, category, doc_ref, unit_ref, kind, fingerprint, scan_state
            ) VALUES ('default', ?, 'A', 'document:A/no-unit-probe.md', NULL, 'no_unit', '', 'pending')"""
            db.execute(insert, snapshot)
            try:
                db.execute(insert, snapshot)
            except sqlite3.IntegrityError as exc:
                assert exc.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE, exc
            else:
                raise AssertionError(
                    "§7.13 SQLite accepted two no_unit rows for the same document and snapshot"
                )
        finally:
            db.rollback()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare", type=Path, required=True)
    _prepare(parser.parse_args().prepare)

"""Acceptance checks for Concept retrieval and carrier selection."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote
from uuid import uuid4

import httpx
from checks._conversation import (
    ask_stable,
    clarifications,
    create_provider,
    delegated_answer,
    sql_blocks,
)
from checks.override_store import has_overrides
from neo4j import GraphDatabase
from sqlglot import exp, parse_one
from sqlglot.errors import ParseError

from semantica_dataagent import knowledge

CARRIER = "concept:carrier"
SALES = "field:flights.flight.sales_carrier"
OPERATING = "field:flights.flight.operating_carrier"
TABLE = "table:flights.flight"
OPERATING_LABEL = "运营承运人"
OPERATING_CONDITION = "operating_flag = 1"
DOCUMENTS = {"document:e2e442/operations.md", "document:e2e442/dispatch.md"}
FIELD_TERM = "晨峰轮值码"
FIELD_TABLE = "table:flights.service_log"
MAPPINGS = {
    SALES: {
        "description": "销售承运人",
        "condition": "sales_flag = 1",
        "is_primary": True,
    },
    OPERATING: {
        "description": OPERATING_LABEL,
        "condition": OPERATING_CONDITION,
        "is_primary": False,
    },
}
SHARED_TERM = "联运验收"
SHARED_CONCEPTS = [f"concept:shared_{suffix}" for suffix in "abcd"]
SHARED_TABLES = [f"table:flights.carrier_{suffix}" for suffix in "abcd"]
LEGACY_QUERIES = (
    ("flight", "tables", TABLE, "exact"),
    ("sales_carrier", "fields", SALES, "exact"),
    (OPERATING_LABEL, "docs", None, "fulltext"),
)


def _search(ctx, query, scope="all", top_k=5):
    response = ctx.rest.get(
        "/api/v1/search", params={"query": query, "scope": scope, "top_k": top_k}
    )
    ctx.require(response.is_success, f"search {query!r}: HTTP {response.status_code}")
    return response.json()


def _refs(rows):
    return [row["ref"] for row in rows]


def _mapping_matches(row, ref):
    return any(
        match.get("concept_ref") == CARRIER
        and all(match.get(key) == value for key, value in MAPPINGS[ref].items())
        and match.get("is_primary") is MAPPINGS[ref]["is_primary"]
        for match in row.get("concept_matches", [])
    )


def check_carrier_candidates_in_rest_and_mcp(ctx):
    params = {"query": "承运人", "scope": "fields", "top_k": 5}
    candidate_order = {}
    for name, rows in (
        ("REST", _search(ctx, **params)),
        ("MCP", ctx.mcp_call("search_knowledge", params)),
    ):
        candidates = {
            row["ref"]: row
            for row in rows
            if row["ref"] in MAPPINGS and row["type"] == "field"
        }
        ctx.require(
            set(candidates) == MAPPINGS.keys(),
            f"{name} missed carrier candidates: {_refs(rows)}",
        )
        for ref, row in candidates.items():
            ctx.require(
                _mapping_matches(row, ref), f"{name} lost mapping metadata: {row}"
            )
        candidate_order[name] = list(candidates)
    return {"candidate_order": candidate_order, "top_k": params["top_k"]}


def check_shared_alias_confidence(ctx):
    # Four graph aliases share the term. At K=1 the lexical alias limit is 3.
    aliases = _search(ctx, SHARED_TERM, "concepts", 10)
    ctx.require(
        {row["ref"] for row in aliases if "alias" in row["sources"]}
        == set(SHARED_CONCEPTS),
        f"expected four alias candidates: {aliases}",
    )
    [top] = _search(ctx, SHARED_TERM, "concepts", 1)
    ctx.require(
        "alias" in top["sources"] and top["confidence"] == "medium",
        f"shared Concept alias at K=1 must remain medium: {top}",
    )

    all_hits = _search(ctx, SHARED_TERM, "all", 20)
    tables = [row for row in all_hits if row["ref"] in SHARED_TABLES]
    ctx.require(
        set(_refs(tables)) == set(SHARED_TABLES), f"four-table fixture: {tables}"
    )
    # Evaluate the actual dual-channel table even when a Concept outranks it.
    ranked = _search(ctx, f"{SHARED_TERM} 机坪调度", "all", 20)
    table = next((row for row in ranked if row["ref"] == SHARED_TABLES[-1]), {})
    ctx.require(
        {"fulltext", "vector"} <= set(table.get("sources", []))
        and table.get("confidence") == "medium",
        f"fourth table must remain medium despite the two search channels: {table}",
    )
    return {"top_alias": top, "fourth_table": table}


def check_field_comment_with_concepts(ctx):
    rows = _search(ctx, FIELD_TERM, "tables")
    owning_table = next((row for row in rows if row["ref"] == FIELD_TABLE), {})
    ctx.require(
        "graph" in owning_table.get("sources", [])
        and all(row["type"] == "table" for row in rows),
        f"field-only term did not recall its owning table: {_refs(rows)}",
    )
    return {
        "field_comment_top_refs": _refs(rows),
        "k": 5,
        "expected_ref": FIELD_TABLE,
    }


def _legacy_hits(ctx):
    hits = {}
    for query, scope, expected, source in LEGACY_QUERIES:
        params = {"query": query, "scope": scope, "top_k": 5}
        rows = _search(ctx, **params)
        mcp_rows = ctx.mcp_call("search_knowledge", params)
        expected_type = {"tables": "table", "fields": "field", "docs": "document"}[
            scope
        ]
        ordered = [row["ref"] for row in rows if row["type"] == expected_type]
        ctx.require(
            ordered == [row["ref"] for row in mcp_rows if row["type"] == expected_type],
            f"REST/MCP {scope} ranking differs: {ordered}",
        )
        matched = [
            row["ref"]
            for row in rows
            if row["type"] == expected_type and source in row["sources"]
        ]
        ctx.require(matched, f"{scope} missing {source} evidence: {rows}")
        if expected is not None:
            ctx.require(
                ordered[0] == matched[0] == expected,
                f"{scope} first hit changed: {ordered}",
            )
        hits[scope] = matched
    return hits


def check_legacy_search_contract(ctx):
    """Use the same queries and expectations in both fixture builds."""
    hits = _legacy_hits(ctx)
    if not has_overrides(ctx.source_dir):
        ctx.require(not _search(ctx, "承运人", "concepts"), "legacy build has Concepts")
        for query, scope, _, _ in LEGACY_QUERIES:
            ctx.require(
                all(not row["concept_matches"] for row in _search(ctx, query, scope)),
                f"legacy {scope} search added Concept mappings",
            )
    return hits


def check_search_storage_budget(ctx):
    # The counters are process-local. Exercise the same search function as
    # REST/MCP in this process, with the harness server's temporary DB and key.
    server = ctx.runtime.server
    ctx.require(server is not None, "harness service was not started")
    environment = dict(
        item.split(b"=", 1)
        for item in Path(f"/proc/{server.pid}/environ").read_bytes().split(b"\0")
        if b"=" in item
    )
    keys = ("DATAAGENT_DB_PATH", "DATAAGENT_ENCRYPTION_KEY")
    settings = {key: os.fsdecode(environment[os.fsencode(key)]) for key in keys}

    counts = {}
    with patch.dict(os.environ, settings):
        for scope, query in (
            ("all", "承运人"),
            ("fields", "承运人"),
            ("concepts", SHARED_TERM),
            ("tables", FIELD_TERM),
            ("docs", OPERATING_LABEL),
            ("tasks", OPERATING_LABEL),
        ):
            before = knowledge.round_trip_counts()
            rows = knowledge.search(query, scope, 5)
            after = knowledge.round_trip_counts()
            delta = {kind: after[kind] - count for kind, count in before.items()}
            ctx.require(
                0 < sum(delta.values()) <= 5,
                f"{scope} search exceeded the storage budget or never measured it: {delta}",
            )
            if scope != "tasks":
                ctx.require(rows, f"{scope} budget search returned no hits")
            counts[scope] = delta
    return counts


def _concept_documents(ctx):
    response = ctx.rest.get(f"/api/v1/concepts/{quote(CARRIER, safe='')}")
    ctx.require(response.is_success, f"concept detail HTTP {response.status_code}")
    return {doc["ref"] for doc in response.json()["documents"]}


def check_concept_document_generation_isolation(ctx):
    foreign_generation = f"i442x_{uuid4().hex}"
    foreign_ref = "document:e2e442/foreign.md"
    current = _concept_documents(ctx)
    ctx.require(
        current == DOCUMENTS, f"current-generation fixture documents: {current}"
    )
    with GraphDatabase.driver(
        ctx.config.neo4j_uri,
        auth=(ctx.config.neo4j_user, ctx.runtime.password),
        connection_timeout=10,
    ) as driver:
        try:
            records, _, _ = driver.execute_query(
                """
                MATCH (current:SDAConcept {generation: $current, ref: $concept})
                CREATE (foreign:SDAEntity:SDAConcept {generation: $foreign, ref: $concept})
                CREATE (doc:SDAEntity:SDADocument {generation: $foreign, ref: $doc})
                CREATE (foreign)-[:REFERENCED_BY]->(doc)
                CREATE (current)-[:REFERENCED_BY]->(doc)
                RETURN doc.ref AS ref
                """,
                current=ctx.generation,
                foreign=foreign_generation,
                concept=CARRIER,
                doc=foreign_ref,
            )
            ctx.require(
                [record["ref"] for record in records] == [foreign_ref],
                "cross-generation edge was not inserted",
            )
            actual = _concept_documents(ctx)
            ctx.require(
                actual == DOCUMENTS, f"foreign-generation document leaked: {actual}"
            )
        finally:
            _, _, _ = driver.execute_query(
                """
                MATCH (n:SDAEntity {generation: $foreign})
                WHERE (n:SDAConcept AND n.ref = $concept) OR (n:SDADocument AND n.ref = $doc)
                DETACH DELETE n
                """,
                foreign=foreign_generation,
                concept=CARRIER,
                doc=foreign_ref,
            )
    return {"document_refs": sorted(actual), "foreign_generation": foreign_generation}


QUESTION = "上月各承运人的订单量"
SQL_REQUEST = "请给出 Hive SQL，不执行查询，并引用所采用口径的字段 ref。"
SAMPLE_QUERIES = (
    ("search_card", "承运人", "fields", tuple(MAPPINGS)),
    ("conversation_choice", "承运人", "fields", tuple(MAPPINGS)),
    ("explicit_operating", OPERATING_LABEL, "fields", (OPERATING,)),
    ("two_documents", "调度月报 运营承运人", "fields", (OPERATING,)),
)


def _choice_request(ctx, sample, question, option_id, label, ref):
    # Mirrors the single-choice request at web/src/chat/useAsk.ts.
    prompt = "\n".join(
        (
            "澄清选择：请只针对当前问题按所选口径继续回答，不要把它作为全局规则。",
            f"问题：{question}",
            f"选项 id：{option_id}",
            f"选项：{label}",
            f"证据：{ref}",
        )
    )
    sample["request_matches_concept_id"] = f"选项 id：{CARRIER}" in prompt.splitlines()
    ctx.require(
        f"证据：{OPERATING}" in prompt.splitlines(),
        "request did not carry the selected mapping ref",
    )
    return prompt


def _uses_operating_definition(sql):
    # The sample asks for a single grouped answer. Inspect the output SELECT
    # so unused CTEs or unrelated subqueries cannot satisfy the assertion.
    select = parse_one(sql, read="hive").unnest()
    if not isinstance(select, exp.Select):
        return False
    group, where = select.args.get("group"), select.args.get("where")
    if group is None or where is None:
        return False
    grouped = {column.name.lower() for column in group.find_all(exp.Column)}
    if "operating_carrier" not in grouped or "sales_carrier" in grouped:
        return False
    predicate = where.this.unnest()
    terms = predicate.flatten() if isinstance(predicate, exp.And) else (predicate,)
    for term in terms:
        term = term.unnest()
        if not isinstance(term, exp.EQ):
            continue
        left, right = term.this, term.expression
        for column, value in ((left, right), (right, left)):
            if (
                isinstance(column, exp.Column)
                and column.name.lower() == "operating_flag"
                and isinstance(value, exp.Literal)
                and value.is_int
                and value.this == "1"
            ):
                return True
    return False


def _require_operating_answer(ctx, sample, sql, citations):
    sample["citation_refs"] = _refs(citations)
    sample["sql_validated"] = bool(sql) and all(
        ctx.mcp_call("validate_sql", {"sql": block, "dialect": "hive"})["status"]
        == "pass"
        for block in sql
    )
    sample["sql_uses_confirmed_mapping"] = sample["sql_validated"] and all(
        _uses_operating_definition(block) for block in sql
    )
    ctx.require(sample["sql_validated"], f"missing or invalid Hive SQL: {sql}")
    ctx.require(
        sample["sql_uses_confirmed_mapping"],
        f"SQL missed the operating definition: {sql}",
    )
    ctx.require(
        OPERATING in sample["citation_refs"], "answer omitted operating field citation"
    )


def _online_ask(ctx, sample, body, *, expect_clarification=False):
    events, retries = ask_stable(
        ctx,
        body,
        attempts=2 - sample["empty_retries"],
        expect_clarification=expect_clarification,
    )
    sample["empty_retries"] += retries
    errors = [data.get("message") for name, data in events if name == "error"]
    ctx.require(not errors, f"agent errors: {errors}")
    return events


def _delegated_once_with_retry(ctx, sample, question):
    # delegated_answer allows two retries by default. Keep its empty-answer
    # detection but cap actual MCP calls at two for this sampling run.
    class RetryBudget:
        calls = 0

        def mcp_call(self, *args, **kwargs):
            ctx.require(self.calls < 2, "delegated answer was empty after one retry")
            sample["empty_retries"] = self.calls
            self.calls += 1
            return ctx.mcp_call(*args, **kwargs)

    answer, _ = delegated_answer(RetryBudget(), question)
    return answer


def _run_agent_sample(ctx, sample, hits, provider):
    scenario = sample["id"]
    body = {**provider, "question": f"{QUESTION}？{SQL_REQUEST}"}
    if scenario == "explicit_operating":
        answer = _delegated_once_with_retry(
            ctx, sample, f"上月各运营承运人的订单量是多少？{SQL_REQUEST}"
        )
        ctx.require(
            answer.get("status") == "completed",
            f"explicit operating question did not complete directly: {answer.get('status')}",
        )
        detail = ctx.rest.get(f"/api/v1/conversations/{answer['conversation_id']}")
        ctx.require(detail.is_success, f"conversation detail HTTP {detail.status_code}")
        turn = next(
            turn for turn in detail.json()["turns"] if turn["id"] == answer["turn_id"]
        )
        sample["clarification_requested"] = any(
            event["type"] == "clarification" for event in turn["events"]
        )
        ctx.require(
            not sample["clarification_requested"],
            "explicit operating question asked for clarification",
        )
        _require_operating_answer(
            ctx,
            sample,
            [item["sql"] for item in answer.get("sql", [])],
            answer.get("citations", []),
        )
        return

    if scenario == "search_card":
        choices = [
            (row["ref"], match)
            for row in hits
            if row["ref"] in MAPPINGS
            for match in row["concept_matches"]
            if match["concept_ref"] == CARRIER
        ]
        ctx.require(
            [ref for ref, _ in choices] == list(MAPPINGS), f"choice order: {choices}"
        )
        ref, match = choices[1]
        label = " · ".join((match["name"], ref, match["condition"]))
        body["question"] = _choice_request(
            ctx, sample, body["question"], match["concept_ref"], label, ref
        )
    elif scenario == "conversation_choice":
        first = _online_ask(ctx, sample, body, expect_clarification=True)
        questions = clarifications(first)
        sample["clarification_requested"] = bool(questions)
        ctx.require(
            questions and not sql_blocks(first),
            "ambiguous question did not stop for clarification",
        )
        options = questions[0]["options"]
        refs = _refs(options)
        ctx.require(
            refs == list(MAPPINGS),
            f"clarification must list the two ordered mappings: {refs}",
        )
        selected = options[1]
        body = {
            "conversation_id": next(
                data["conversation_id"]
                for name, data in first
                if name == "conversation"
            ),
            "question": _choice_request(
                ctx,
                sample,
                questions[0]["question"],
                selected["id"],
                selected["label"],
                selected["ref"],
            ),
        }
    elif scenario == "two_documents":
        documents = _search(ctx, "调度月报", "docs")
        sample["document_refs"] = sorted({row["doc_id"] for row in documents})
        ctx.require(
            DOCUMENTS <= set(sample["document_refs"]), "missing corroborating documents"
        )
        body["question"] = f"按调度月报口径，{QUESTION}是多少？{SQL_REQUEST}"

    events = _online_ask(ctx, sample, body)
    asked_again = bool(clarifications(events))
    sample["clarification_requested"] = sample["clarification_requested"] or asked_again
    ctx.require(not asked_again, f"{scenario} unexpectedly stopped for clarification")
    ctx.require(events and events[-1][0] == "done", "missing final answer")
    _require_operating_answer(
        ctx, sample, sql_blocks(events), events[-1][1].get("citations", [])
    )
    if scenario == "two_documents":
        cited_documents = {ref.split("#", 1)[0] for ref in sample["citation_refs"]}
        ctx.require(
            DOCUMENTS <= cited_documents,
            "answer did not cite both supporting documents",
        )
    if scenario in ("search_card", "conversation_choice"):
        sample["clarification_completed"] = True
        ctx.require(
            sample["request_matches_concept_id"],
            "selection request option id did not carry the selected Concept ref",
        )


def check_agent_samples(ctx):
    provider_id, model = create_provider(
        ctx,
        name="Issue 442 E2E",
        secret=os.environ.get("TEST_PI_API_KEY", "local-gateway"),
    )
    provider = {"agent": "pi", "provider_id": provider_id, "model": model}
    settings = ctx.rest.put(
        "/api/v1/settings",
        json={
            "values": {
                "assistant_agent": "pi",
                "assistant_provider_id": provider_id,
                "assistant_model": model,
            }
        },
    )
    ctx.require(settings.is_success, f"assistant settings HTTP {settings.status_code}")
    samples = []
    for scenario, query, scope, expected in SAMPLE_QUERIES:
        k = 5
        sample = {
            "id": scenario,
            "k": k,
            "returned": None,
            "expected_refs": expected,
            "expected_in_top_k": None,
            "clarification_required": scenario == "conversation_choice",
            "clarification_requested": False,
            "clarification_completed": False
            if scenario in ("conversation_choice", "search_card")
            else None,
            "sql_validated": None,
            "sql_uses_confirmed_mapping": None,
            "empty_retries": 0,
        }
        try:
            hits = _search(ctx, query, scope, k)
            sample["returned"] = len(hits)
            sample["expected_in_top_k"] = set(expected) <= set(_refs(hits))
            ctx.require(
                sample["expected_in_top_k"],
                f"expected fields missed top {k}: {_refs(hits)}",
            )
            _run_agent_sample(ctx, sample, hits, provider)
        except (AssertionError, RuntimeError, httpx.HTTPError, ParseError) as exc:
            sample["failure"] = str(exc)
        samples.append(sample)
    return {"ok": all("failure" not in item for item in samples), "info": samples}

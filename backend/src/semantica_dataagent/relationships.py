"""Reconcile relationships after writing or removing source-owned nodes."""

import json
import re
from collections import defaultdict

from .markdown import doc_ref, table_name
from .provenance import graph_fact_metadata
from .stage_contract import delete_batches

RELATIONSHIP_BATCH_SIZE = 2000

_IDENT = r'(?:[`"]?[A-Za-z_][A-Za-z0-9_]*[`"]?)'
_TABLE_MENTION_RE = re.compile(
    rf'(?<![A-Za-z0-9_`"]){_IDENT}(?:\s*\.\s*{_IDENT})+(?![A-Za-z0-9_`"])'
)


def is_effective_relationship(relationship: dict) -> bool:
    """Read lifecycle from the generation's projected relationship."""
    state = relationship.get("state")
    if isinstance(state, str):
        state = json.loads(state)
    return state is None or state.get("lifecycle", "active") == "active"


def link_document_sections(execute, generation, rows, previous_generation=None):
    """Materialize the new snapshot, carrying forward unchanged instances."""
    execute(
        """UNWIND $rows AS row
        MATCH (d:SDAEntity:SDADocument {generation:$generation, ref:row.doc_ref})
        OPTIONAL MATCH (old_doc:SDAEntity:SDADocument {generation:$previous_generation, ref:row.doc_ref})
            -[:HAS_SECTION]->(prior:SDAEntity:SDASection {generation:$previous_generation, ref:row.ref})
        WHERE prior.anchor_sha256 = row.anchor_sha256
            AND prior.line_start = row.line_start AND prior.line_end = row.line_end
        CREATE (d)-[:HAS_SECTION]->(s:SDAEntity:SDASection)
        SET s = CASE WHEN prior IS NULL THEN row ELSE properties(prior) END,
            s.generation = $generation""",
        {
            "rows": rows,
            "generation": generation,
            "previous_generation": previous_generation,
        },
    )


def link_table_documents(execute, generation, rows):
    """Merge HAS_DOCUMENT edges between SDATable and SDADocument nodes."""
    return execute(
        "UNWIND $rows AS row MATCH (d:SDADocument {generation:$generation, ref:row.ref}), (t:SDATable {generation:$generation, database:row.database, name:row.name}) WHERE coalesce(t.catalog, '') = coalesce(row.catalog, '') MERGE (t)-[:HAS_DOCUMENT]->(d)",
        {"generation": generation, "rows": rows},
    )


def _reconcile_document_table_links(storage, records, generation):
    """Link documents to tables mentioned in document text or dictionary filenames."""
    tables = {
        (
            (record.data.get("catalog") or "").casefold(),
            record.data["database"].casefold(),
            record.data["name"].casefold(),
        ): (
            record.data.get("catalog") or "",
            record.data["database"],
            record.data["name"],
        )
        for record in records
        if record.kind == "table"
    }
    links = []
    seen_links = set()
    for record in records:
        if record.kind != "document":
            continue
        path = record.data["path"]
        if path == "index.md":
            continue
        candidates = []
        for chain in _TABLE_MENTION_RE.findall(record.data["content"]):
            parts = [re.sub(r'[`"\s]', "", part) for part in chain.split(".")]
            if len(parts) >= 3:
                three = (
                    parts[0].casefold(),
                    parts[1].casefold(),
                    parts[2].casefold(),
                )
                if three not in tables:
                    continue
                candidates.append(three)
            elif len(parts) == 2:
                candidates.append(("", parts[0].casefold(), parts[1].casefold()))
        match = table_name(path)
        if match:
            cat, db, tbl = match if len(match) == 3 else ("", *match)
            candidates.append((cat.casefold(), db.casefold(), tbl.casefold()))
        ref = doc_ref(record.data["category"], path)
        for key in candidates:
            actual = tables.get(key)
            if actual and (ref, *actual) not in seen_links:
                seen_links.add((ref, *actual))
                links.append(
                    {
                        "ref": ref,
                        "catalog": actual[0],
                        "database": actual[1],
                        "name": actual[2],
                    }
                )
    if getattr(storage, "is_incremental", False):
        rebuilt_doc_refs = getattr(storage, "rebuilt_doc_refs", set())
        rebuilt_table_keys = getattr(storage, "rebuilt_table_keys", set())
        links = [
            link
            for link in links
            if link["ref"] in rebuilt_doc_refs
            or (link["catalog"], link["database"], link["name"]) in rebuilt_table_keys
        ]
        if not links:
            return
    link_table_documents(storage.execute, generation, links)


def _reconcile_foreign_keys(storage, records, generation):
    """Validate and reconcile explicit RELATES_TO edges against full records."""
    from .knowledge import reference
    from .semantic_overrides import structure_provenance

    table_set = {
        (r.data.get("catalog") or "", r.data["database"], r.data["name"])
        for r in records
        if r.kind == "table"
    }
    table_fields = defaultdict(set)
    for r in records:
        if r.kind == "field":
            d = r.data
            table_fields[(d.get("catalog") or "", d["database"], d["table"])].add(
                d["name"]
            )
    rel_rows = []
    seen_rel_refs = set()
    for record in records:
        if record.kind != "relationship":
            continue
        d = record.data
        from_catalog = d.get("from_catalog") or ""
        to_catalog = d.get("to_catalog") or ""
        from_key = (from_catalog, d["from_database"], d["from_table"])
        to_key = (to_catalog, d["to_database"], d["to_table"])
        from_cols = d.get("from_columns") or []
        to_cols = d.get("to_columns") or []
        if not from_cols or len(from_cols) != len(to_cols):
            raise ValueError(
                f"Relationship {d['name']} must have equal non-empty from_columns and to_columns"
            )
        if from_key not in table_set:
            raise ValueError(f"Relationship {d['name']} refers to missing source table")
        if to_key not in table_set:
            raise ValueError(f"Relationship {d['name']} refers to missing target table")
        missing_from = [c for c in from_cols if c not in table_fields[from_key]]
        if missing_from:
            raise ValueError(
                f"Relationship {d['name']} refers to missing source columns: {', '.join(missing_from)}"
            )
        missing_to = [c for c in to_cols if c not in table_fields[to_key]]
        if missing_to:
            raise ValueError(
                f"Relationship {d['name']} refers to missing target columns: {', '.join(missing_to)}"
            )
        rel_ref = reference("relationship", d)
        if rel_ref in seen_rel_refs:
            raise ValueError("Duplicate relationship reference")
        seen_rel_refs.add(rel_ref)
        from_full = ".".join(p for p in from_key if p)
        to_full = ".".join(p for p in to_key if p)
        rel_rows.append(
            {
                "from_catalog": from_catalog,
                "from_database": d["from_database"],
                "from_table_name": d["from_table"],
                "to_catalog": to_catalog,
                "to_database": d["to_database"],
                "to_table_name": d["to_table"],
                "props": {
                    **structure_provenance("relationship", d),
                    **graph_fact_metadata(d),
                    "name": d["name"],
                    "ref": rel_ref,
                    "from_table": from_full,
                    "to_table": to_full,
                    "from_columns": list(from_cols),
                    "to_columns": list(to_cols),
                    "description": d.get("description") or "",
                    "instructions": d.get("instructions") or "",
                    "source_file": record.source_file,
                    "source_key": record.source_key or record.source_file,
                    "source_files": list(record.source_files),
                    "build_id": storage.build_id,
                },
            }
        )
    delete_batches(
        storage.execute,
        "MATCH (:SDATable {generation:$generation})-[r:RELATES_TO]->(:SDATable {generation:$generation}) WHERE NOT r.ref IN $refs",
        "r",
        {"generation": generation, "refs": [row["props"]["ref"] for row in rel_rows]},
    )
    storage.execute(
        """UNWIND $rows AS row
        MATCH (a:SDATable {generation:$generation, database:row.from_database, name:row.from_table_name})
        WHERE coalesce(a.catalog, '') = row.from_catalog
        MATCH (b:SDATable {generation:$generation, database:row.to_database, name:row.to_table_name})
        WHERE coalesce(b.catalog, '') = row.to_catalog
        MERGE (a)-[r:RELATES_TO {ref: row.props.ref}]->(b)
        ON CREATE SET r = row.props
        SET r.provenance = row.props.provenance, r.fingerprints = row.props.fingerprints,
            r.state = row.props.state
        WITH r, row
        WHERE r.name <> row.props.name
           OR r.from_table <> row.props.from_table
           OR r.to_table <> row.props.to_table
           OR r.from_columns <> row.props.from_columns
           OR r.to_columns <> row.props.to_columns
           OR coalesce(r.description, '') <> coalesce(row.props.description, '')
           OR coalesce(r.instructions, '') <> coalesce(row.props.instructions, '')
           OR coalesce(r.source_file, '') <> coalesce(row.props.source_file, '')
           OR coalesce(r.source_key, '') <> coalesce(row.props.source_key, '')
           OR coalesce(r.source_files, []) <> row.props.source_files
        SET r = row.props""",
        {"generation": generation, "rows": rel_rows},
    )


def _link_nodes(storage, label, where_clause, query_params, link_query, generation):
    where = f"{where_clause} " if where_clause else ""
    nodes = storage.execute(
        f"MATCH (n:{label} {{generation:$generation}}) {where}RETURN elementId(n) AS id",
        query_params,
    )
    ids = [node["id"] for node in nodes]
    for offset in range(0, len(ids), RELATIONSHIP_BATCH_SIZE):
        storage.execute(
            f"MATCH (n:{label} {{generation:$generation}}) WHERE elementId(n) IN $ids "
            + link_query,
            {
                "generation": generation,
                "ids": ids[offset : offset + RELATIONSHIP_BATCH_SIZE],
            },
        )


def reconcile(storage, records, generation):
    categories = {}
    for record in records:
        if record.kind == "document":
            categories.setdefault(record.data["category"], []).append(record)
    rows = []
    for category, documents in categories.items():
        owner = next(
            (r for r in documents if r.data["path"] == "index.md"), documents[0]
        )
        rows.append(
            {
                "name": category,
                "ref": "category:" + category,
                "source_file": owner.source_file,
                "source_key": owner.source_key or owner.source_file,
                "source_files": list(owner.source_files),
            }
        )
    delete_batches(
        storage.execute,
        "MATCH (c:SDACategory {generation:$generation}) WHERE c.name IN $categories WITH c ORDER BY elementId(c) WITH c.name AS name, collect(c) AS nodes UNWIND nodes[1..] AS duplicate",
        "duplicate",
        {"generation": generation, "categories": list(categories)},
        detach=True,
    )
    delete_batches(
        storage.execute,
        "MATCH (c:SDACategory {generation:$generation}) WHERE NOT c.name IN $categories",
        "c",
        {"generation": generation, "categories": list(categories)},
        detach=True,
    )
    storage.execute(
        "UNWIND $rows AS row MERGE (c:SDAEntity:SDACategory {generation:$generation, name:row.name}) ON CREATE SET c.ref = row.ref, c.source_file = row.source_file, c.source_key = row.source_key, c.source_files = row.source_files, c.build_id = $build_id WITH c, row WHERE c.source_file <> row.source_file OR c.source_key <> row.source_key OR c.source_files <> row.source_files SET c.source_file = row.source_file, c.source_key = row.source_key, c.source_files = row.source_files, c.build_id = $build_id",
        {"generation": generation, "rows": rows, "build_id": storage.build_id},
    )
    is_incremental = bool(getattr(storage, "is_incremental", False))
    build_id = getattr(storage, "build_id", None)
    rebuilt_table_keys = set(getattr(storage, "rebuilt_table_keys", set()))
    rebuilt_field_tables = set(getattr(storage, "rebuilt_field_tables", set()))
    rebuilt_dim_tables = set(getattr(storage, "rebuilt_dim_tables", set()))
    rebuilt_doc_refs = set(getattr(storage, "rebuilt_doc_refs", set()))

    if is_incremental:
        field_tables = [
            {"catalog": c, "database": db, "table": tbl}
            for c, db, tbl in sorted(rebuilt_table_keys | rebuilt_field_tables)
        ]
        dim_tables = [
            {"catalog": catalog, "database": db, "table": tbl}
            for catalog, db, tbl in sorted(rebuilt_field_tables | rebuilt_dim_tables)
        ]
        doc_refs = sorted(rebuilt_doc_refs)
        scoped_queries = []
        if field_tables:
            scoped_queries.append(
                (
                    "SDAField",
                    (
                        "WHERE ($build_id IS NOT NULL AND n.build_id = $build_id) "
                        "OR any(t IN $tables WHERE t.database = n.database AND t.table = n.table AND coalesce(t.catalog, '') = coalesce(n.catalog, ''))"
                    ),
                    {
                        "generation": generation,
                        "build_id": build_id,
                        "tables": field_tables,
                    },
                    "MATCH (t:SDATable {generation:$generation, database:n.database, name:n.table}) WHERE coalesce(t.catalog, '') = coalesce(n.catalog, '') MERGE (t)-[:HAS_FIELD]->(n)",
                )
            )
        if dim_tables:
            scoped_queries.append(
                (
                    "SDADimensionValue",
                    (
                        "WHERE ($build_id IS NOT NULL AND n.build_id = $build_id) "
                        "OR any(t IN $tables WHERE t.database = n.database AND t.table = n.table AND coalesce(t.catalog, '') = coalesce(n.catalog, ''))"
                    ),
                    {
                        "generation": generation,
                        "build_id": build_id,
                        "tables": dim_tables,
                    },
                    "MATCH (f:SDAField {generation:$generation, database:n.database, table:n.table, name:n.field}) WHERE NOT coalesce(n.ambiguous_catalog, false) AND coalesce(f.catalog, '') = coalesce(n.catalog, '') MERGE (f)-[:HAS_VALUE]->(n)",
                )
            )
        if doc_refs:
            scoped_queries.append(
                (
                    "SDADocument",
                    "WHERE ($build_id IS NOT NULL AND n.build_id = $build_id) OR n.ref IN $doc_refs",
                    {
                        "generation": generation,
                        "build_id": build_id,
                        "doc_refs": doc_refs,
                    },
                    "MATCH (c:SDACategory {generation:$generation, name:n.category}) MERGE (c)-[:HAS_DOCUMENT]->(n)",
                )
            )
        for label, where_clause, query_params, link_query in scoped_queries:
            _link_nodes(
                storage, label, where_clause, query_params, link_query, generation
            )
    else:
        for label, link_query in (
            (
                "SDAField",
                "MATCH (t:SDATable {generation:$generation, database:n.database, name:n.table}) WHERE coalesce(t.catalog, '') = coalesce(n.catalog, '') MERGE (t)-[:HAS_FIELD]->(n)",
            ),
            (
                "SDADimensionValue",
                "MATCH (f:SDAField {generation:$generation, database:n.database, table:n.table, name:n.field}) WHERE NOT coalesce(n.ambiguous_catalog, false) AND coalesce(f.catalog, '') = coalesce(n.catalog, '') MERGE (f)-[:HAS_VALUE]->(n)",
            ),
            (
                "SDADocument",
                "MATCH (c:SDACategory {generation:$generation, name:n.category}) MERGE (c)-[:HAS_DOCUMENT]->(n)",
            ),
        ):
            _link_nodes(
                storage, label, "", {"generation": generation}, link_query, generation
            )
    _reconcile_document_table_links(storage, records, generation)

    lineage = [
        {
            **record.data,
            "source_file": record.source_file,
            "source_key": record.source_key or record.source_file,
            "source_files": list(record.source_files),
        }
        for record in records
        if record.kind == "lineage"
    ]
    from .task_stage import _physical_edge_rows, _table_resolver

    resolve, _ = _table_resolver(records)
    storage.execute(
        """UNWIND $rows AS row
        MATCH (up:SDATable {generation:$generation, database:row.source.database, name:row.source.name})
        WHERE coalesce(up.catalog, '') = row.source.catalog
        MATCH (down:SDATable {generation:$generation, database:row.target.database, name:row.target.name})
        WHERE coalesce(down.catalog, '') = row.target.catalog
        MERGE (up)-[r:DEPENDS_ON {task_id: coalesce(row.properties.task_id, ''), upstream: row.properties.upstream, downstream: row.properties.downstream}]->(down)
        ON CREATE SET r.evidence = row.properties.evidence, r.parse_status = row.properties.parse_status, r.source_file = row.properties.source_file, r.source_key = row.properties.source_key, r.source_files = row.properties.source_files, r.build_id = $build_id""",
        {
            "generation": generation,
            "rows": _physical_edge_rows(lineage, resolve),
            "build_id": storage.build_id,
        },
    )
    _reconcile_foreign_keys(storage, records, generation)

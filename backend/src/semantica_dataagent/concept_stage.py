"""Write ontology nodes, relationships and vectors for one generation."""

import json
import os
from hashlib import sha256
from urllib.parse import unquote

from .refs import bounded_ref
from .stage_contract import WRITE_BATCH_SIZE, StageResult

_WARNING_LIMIT = 20


def evidence_line_errors(data):
    """Check cross-field constraints after validating the evidence schema."""
    return [
        f"evidence[{index}]: line_start must not exceed line_end"
        for index, entry in enumerate(data.get("evidence", ()))
        if "line_start" in entry and entry["line_start"] > entry["line_end"]
    ]


def grain_field_refs(grain: dict) -> list[str]:
    refs = list(grain.get("entity_keys", ()))
    if time := grain.get("time"):
        refs.append(time["field_ref"])
    return refs


def _metric_dependency_rows(metrics, generation, storage):
    from .knowledge import reference

    rows = []
    entity_keys = {}
    for metric in metrics.values():
        dependencies = metric.pop("dependencies", None)
        fields = {}
        if dependencies is not None:
            metric["dependencies_json"] = json.dumps(dependencies, ensure_ascii=False)
            fields = dependencies["field_refs"].copy()
        grain = metric.pop("grain", None)
        if isinstance(grain, str):
            grain = {"description": grain, "legacy_unstructured": True}
        if grain is not None:
            metric["grain_json"] = json.dumps(grain, ensure_ascii=False)
            metric["grain_is_structured"] = not grain.get("legacy_unstructured")
            if time := grain.get("time"):
                metric["grain_time_unit"] = time["unit"]
            if keys := grain.get("entity_keys"):
                entity_keys[metric["ref"]] = bounded_ref(keys[0])
            fields["grain"] = [*fields.get("grain", ()), *grain_field_refs(grain)]
        for role, targets in fields.items():
            rows.extend(
                {"metric_ref": metric["ref"], "target_ref": target, "role": role}
                for target in dict.fromkeys(bounded_ref(ref) for ref in targets)
            )

    refs = sorted({row["target_ref"] for row in rows})
    found = {}
    for offset in range(0, len(refs), WRITE_BATCH_SIZE):
        found.update(
            (field["ref"], field)
            for field in storage.execute(
                """MATCH (f:SDAEntity {generation:$generation})
                WHERE f.ref IN $refs AND f:SDAField
                RETURN f.ref AS ref, f.catalog AS catalog, f.database AS database, f.table AS table""",
                {
                    "generation": generation,
                    "refs": refs[offset : offset + WRITE_BATCH_SIZE],
                },
            )
        )
    for row in rows:
        if row["target_ref"] not in found:
            raise ValueError(
                "metric_definition {metric_ref} DEPENDS_ON ({role}) 指向不存在的字段 {target_ref}".format(
                    **row
                )
            )
    for metric in metrics.values():
        if key := entity_keys.get(metric["ref"]):
            field = found[key]
            # This property indexes the first entity key's table. The full key
            # set, including keys on other tables, lives in JSON and the edges.
            metric["grain_entity_table_ref"] = reference(
                "table",
                {
                    "catalog": field["catalog"],
                    "database": field["database"],
                    "name": field["table"],
                },
            )
    return rows


def vector_text(item: dict) -> str:
    """Build deterministic embedding text for a Concept."""
    parts = [
        item.get("name"),
        item.get("description"),
        " ".join(sorted(s for s in (item.get("synonyms") or ()) if s)),
    ]
    return " ".join(part for part in parts if part).strip()


def _metric_vector_text(item: dict) -> str:
    name = (item.get("name") or "").strip() or item.get("legacy_key") or item["ref"]
    return " ".join(filter(None, (name, item.get("description"), item["expression"])))


def vector_texts(records) -> list[str]:
    return [
        vector_text(record.data)
        if record.kind == "concept"
        else _metric_vector_text(record.data)
        for record in records
        if record.kind in {"concept", "metric_definition"}
    ]


def _mapping_rows(mappings, generation, storage):
    target_refs = {
        mapping["ref"]: bounded_ref(mapping["ref"]) for _, mapping in mappings
    }
    refs = sorted(set(target_refs.values()))
    found = set()
    for offset in range(0, len(refs), WRITE_BATCH_SIZE):
        found.update(
            row["ref"]
            for row in storage.execute(
                """MATCH (n:SDAEntity {generation:$generation})
                WHERE n.ref IN $refs AND (n:SDAField OR n:SDATable)
                RETURN n.ref AS ref""",
                {
                    "generation": generation,
                    "refs": refs[offset : offset + WRITE_BATCH_SIZE],
                },
            )
        )

    rows = {}
    warnings = []
    dangling = 0
    duplicate = 0
    for concept_ref, mapping in mappings:
        target_ref = target_refs[mapping["ref"]]
        if target_ref not in found:
            dangling += 1
            if len(warnings) < _WARNING_LIMIT:
                warnings.append(
                    f"concept {concept_ref} maps_to 指向不存在的端点 {mapping['ref']}"
                )
            continue
        key = (concept_ref, target_ref)
        if key in rows:
            duplicate += 1
            if len(warnings) < _WARNING_LIMIT:
                warnings.append(
                    f"concept {concept_ref} maps_to 重复指向 {mapping['ref']}，保留首条映射"
                )
            continue
        rows[key] = {
            "concept_ref": bounded_ref(concept_ref),
            "target_ref": target_ref,
            "properties": {
                attr: mapping[attr]
                for attr in ("description", "is_primary", "condition")
                if mapping.get(attr) is not None
            },
        }
    if omitted := dangling + duplicate - len(warnings):
        warnings.append(f"concept maps_to 另有 {omitted} 条")
    return list(rows.values()), dangling, duplicate, warnings


def _write_references(references, generation, storage):
    unique = {}
    warnings = []
    duplicate = 0
    for concept_ref, document_ref in references:
        key = (bounded_ref(concept_ref), bounded_ref(document_ref))
        if key in unique:
            duplicate += 1
            if len(warnings) < _WARNING_LIMIT:
                warnings.append(
                    f"concept {concept_ref} references 重复指向 {document_ref}"
                )
        else:
            unique[key] = (concept_ref, document_ref)

    found = set()
    if unique:
        rows = storage.execute(
            """UNWIND $rows AS row
            MATCH (c:SDAConcept {generation:$generation, ref:row.concept_ref})
            MATCH (d:SDADocument {generation:$generation, ref:row.target_ref})
            CREATE (c)-[:REFERENCED_BY]->(d)
            RETURN c.ref AS concept_ref, d.ref AS target_ref""",
            {
                "generation": generation,
                "rows": [
                    {"concept_ref": concept_ref, "target_ref": target_ref}
                    for concept_ref, target_ref in unique
                ],
            },
        )
        found.update((row["concept_ref"], row["target_ref"]) for row in rows)

    dangling = len(unique) - len(found)
    for key, (concept_ref, document_ref) in unique.items():
        if len(warnings) == _WARNING_LIMIT:
            break
        if key not in found:
            warnings.append(
                f"concept {concept_ref} references 指向不存在的文档 {document_ref}"
            )
    if omitted := dangling + duplicate - len(warnings):
        warnings.append(f"concept references 另有 {omitted} 条")
    return len(found), dangling, duplicate, warnings


def _write_evidence(declarations, generation, storage):
    if not declarations:
        return []

    from .project_context import from_values

    project_id = from_values(storage._settings).project_id
    rows = {}
    for owner_kind, owner_ref, declaration in declarations:
        doc_ref = declaration["doc_ref"]
        identity = (
            owner_ref,
            declaration["attribute"],
            doc_ref,
            declaration.get("section_ref"),
        )
        if identity in rows:
            continue
        ref = "evidence:" + sha256(json.dumps(identity).encode()).hexdigest()
        category = unquote(doc_ref.removeprefix("document:").partition("/")[0])
        rows[identity] = {
            **declaration,
            "ref": ref,
            "owner_kind": owner_kind,
            "owner_ref": owner_ref,
            "category": category,
            "project_id": project_id,
        }

    return storage.execute(
        """UNWIND $rows AS row
        MATCH (owner:SDAEntity {generation:$generation, ref:row.owner_ref})
        WHERE owner:SDAConcept OR owner:SDAMetricDefinition
        OPTIONAL MATCH (d:SDADocument {generation:$generation, ref:row.target_ref})
        OPTIONAL MATCH (d)-[:HAS_SECTION]->(s:SDASection {generation:$generation, ref:row.section_ref})
        CREATE (owner)-[:HAS_EVIDENCE]->(e:SDAEntity:SDAEvidence)
        SET e = row, e.target_ref = null, e.generation = $generation,
            e.category = coalesce(d.category, row.category),
            e.status = CASE
                WHEN d IS NULL THEN 'missing'
                WHEN row.section_ref IS NULL THEN 'fresh'
                WHEN s IS NULL THEN 'missing'
                WHEN s.anchor_sha256 = row.anchor_sha256 THEN 'fresh'
                ELSE 'drifted'
            END
        WITH owner, e
        WHERE owner:SDAMetricDefinition AND e.status = 'fresh'
        RETURN DISTINCT owner.ref AS ref, e.category AS category""",
        {
            "generation": generation,
            "rows": [
                {**row, "target_ref": bounded_ref(row["doc_ref"])}
                for row in rows.values()
            ],
        },
    )


def _evidence_ref(owner_ref: str, declaration: dict) -> str:
    identity = (
        owner_ref,
        declaration["attribute"],
        declaration["doc_ref"],
        declaration.get("section_ref"),
    )
    return "evidence:" + sha256(json.dumps(identity).encode()).hexdigest()


def _obligation_bindings(project_id, generation, doc_refs):
    """Map (doc_ref, section_ref, target) to a real migration obligation key."""
    if not project_id or not doc_refs or not os.environ.get("DATAAGENT_DB_PATH"):
        return {}
    from sqlalchemy import select

    from .db import CoverageStatement, MigrationObligation, sessions
    from .migration_obligations import obligation_key

    with sessions()() as db:
        obligations = set(
            db.execute(
                select(
                    MigrationObligation.doc_ref, MigrationObligation.obligation_key
                ).where(
                    MigrationObligation.project_id == project_id,
                    MigrationObligation.doc_ref.in_(doc_refs),
                    MigrationObligation.status == "expressed",
                )
            ).all()
        )
        rows = db.scalars(
            select(CoverageStatement).where(
                CoverageStatement.project_id == project_id,
                CoverageStatement.generation == generation,
                CoverageStatement.doc_ref.in_(doc_refs),
                CoverageStatement.disposition == "expressed",
            )
        ).all()
    candidates = {}
    for row in rows:
        evidence = row.evidence or {}
        target = evidence.get("target")
        statement = evidence.get("statement")
        if not target or not statement:
            continue
        key = obligation_key(row.doc_ref, statement)
        if (row.doc_ref, key) not in obligations:
            continue
        candidates.setdefault(
            (row.doc_ref, evidence.get("section_ref"), target), set()
        ).add(key)
    bindings = {}
    for identity, keys in candidates.items():
        if len(keys) == 1:
            bindings[identity] = next(iter(keys))
    return bindings


def _bind_provenance(record, owner_ref, bindings):
    """Attach evidence refs and obligation keys to a record's declarations."""
    declarations = list(record.data.get("evidence") or ())
    if not declarations:
        return declarations
    attributes = (record.data.get("provenance") or {}).get("attributes") or {}
    enriched = []
    for declaration in declarations:
        if not isinstance(declaration, dict) or not declaration.get("doc_ref"):
            enriched.append(declaration)
            continue
        key = bindings.get(
            (declaration["doc_ref"], declaration.get("section_ref"), owner_ref)
        ) or bindings.get((declaration["doc_ref"], None, owner_ref))
        item = {**declaration}
        if key:
            item["source_obligation_key"] = key
        enriched.append(item)
        source = attributes.get(declaration.get("attribute"))
        if isinstance(source, dict):
            ref = _evidence_ref(owner_ref, declaration)
            source["evidence_refs"] = list(
                dict.fromkeys([*(source.get("evidence_refs") or ()), ref])
            )
            if key:
                source["obligation_key"] = key
    return enriched


def write(records, generation, storage):
    if storage.is_incremental and storage.all_records is not None:
        records = storage.all_records

    from .project_context import from_values
    from .provenance import graph_properties
    from .semantic_overrides import structure_provenance

    project_id = from_values(storage._settings).project_id
    doc_refs = {
        declaration["doc_ref"]
        for record in records
        if record.kind in {"concept", "metric_definition"}
        for declaration in (record.data.get("evidence") or ())
        if isinstance(declaration, dict) and declaration.get("doc_ref")
    }
    bindings = _obligation_bindings(project_id, generation, doc_refs)
    concepts, metrics, mappings, references, evidence = {}, {}, [], [], []
    for record in records:
        if record.kind not in {"concept", "metric_definition"}:
            continue
        owner_ref = bounded_ref(record.data["ref"])
        declarations = _bind_provenance(record, owner_ref, bindings)
        row = {
            **graph_properties(record.data),
            **structure_provenance(record.kind, record.data),
            "source_file": record.source_file,
            "source_key": record.source_key or record.source_file,
            "source_files": list(record.source_files),
            "build_id": storage.build_id,
        }
        ref = row["ref"]
        nodes = concepts if record.kind == "concept" else metrics
        if ref in concepts or ref in metrics:
            raise ValueError(f"Duplicate ontology ref: {ref}")
        row["ref"] = owner_ref
        declared_mappings = row.pop("maps_to", ())
        mappings.extend((ref, mapping) for mapping in declared_mappings)
        if record.kind == "concept":
            row["mapping_refs"] = [mapping["ref"] for mapping in declared_mappings]
        row.pop("evidence", None)
        evidence.extend((record.kind, row["ref"], entry) for entry in declarations)
        if record.kind == "concept":
            targets = row.pop("references", ())
            references.extend((ref, target) for target in targets)
            evidence.extend(
                (
                    record.kind,
                    row["ref"],
                    {"attribute": "references", "doc_ref": target},
                )
                for target in targets
            )
        elif row["ref"] != ref:
            row["canonical_ref"] = ref
        nodes[ref] = row
    if not concepts and not metrics:
        return StageResult()

    depends_on = _metric_dependency_rows(metrics, generation, storage)
    maps_to, dangling, duplicate, warnings = _mapping_rows(
        mappings, generation, storage
    )
    has_metric = []
    orphans = 0
    for ref, metric in metrics.items():
        concept_ref = metric.get("concept_ref")
        if concept_ref is None:
            continue
        metric["concept_ref"] = bounded_ref(concept_ref)
        if metric["concept_ref"] != concept_ref:
            metric["canonical_concept_ref"] = concept_ref
        if concept_ref in concepts:
            has_metric.append(
                {"concept_ref": metric["concept_ref"], "metric_ref": metric["ref"]}
            )
        else:
            orphans += 1
            if orphans <= _WARNING_LIMIT:
                warnings.append(
                    f"metric_definition {ref} concept_ref 指向不存在的概念 {concept_ref}"
                )
    if orphans > _WARNING_LIMIT:
        warnings.append(
            f"metric_definition concept_ref 另有 {orphans - _WARNING_LIMIT} 条"
        )

    if concepts:
        storage.execute(
            """UNWIND $rows AS row CREATE (n:SDAEntity:SDAConcept)
            SET n = row, n.generation = $generation""",
            {"generation": generation, "rows": list(concepts.values())},
        )
    if metrics:
        storage.execute(
            """UNWIND $rows AS row CREATE (n:SDAEntity:SDAMetricDefinition)
            SET n = row, n.generation = $generation""",
            {"generation": generation, "rows": list(metrics.values())},
        )
    if maps_to:
        storage.execute(
            """UNWIND $rows AS row
            MATCH (c:SDAConcept {generation:$generation, ref:row.concept_ref})
            MATCH (target:SDAEntity {generation:$generation, ref:row.target_ref})
            WHERE target:SDAField OR target:SDATable
            CREATE (c)-[r:MAPS_TO]->(target) SET r = row.properties""",
            {"generation": generation, "rows": maps_to},
        )
    if has_metric:
        storage.execute(
            """UNWIND $rows AS row
            MATCH (c:SDAConcept {generation:$generation, ref:row.concept_ref})
            MATCH (m:SDAMetricDefinition {generation:$generation, ref:row.metric_ref})
            CREATE (c)-[:HAS_METRIC]->(m)""",
            {"generation": generation, "rows": has_metric},
        )
    if depends_on:
        written = storage.execute(
            """UNWIND $rows AS row
            MATCH (m:SDAMetricDefinition {generation:$generation, ref:row.metric_ref})
            MATCH (f:SDAEntity {generation:$generation, ref:row.target_ref})
            WHERE f:SDAField
            CREATE (m)-[:DEPENDS_ON {role:row.role}]->(f)
            RETURN count(*) AS written""",
            {"generation": generation, "rows": depends_on},
        )
        if sum(batch["written"] for batch in written) != len(depends_on):
            raise ValueError("metric_definition DEPENDS_ON 端点在写入期间发生变化")
    referenced_by, dangling_references, duplicate_references, reference_warnings = (
        _write_references(references, generation, storage)
    )
    warnings.extend(reference_warnings)
    evidence_categories = {}
    for resolved in _write_evidence(evidence, generation, storage):
        evidence_categories.setdefault(resolved["ref"], set()).add(resolved["category"])
    if evidence_categories:
        storage.execute(
            """UNWIND $rows AS row
            MATCH (m:SDAMetricDefinition {generation:$generation, ref:row.ref})
            SET m.evidence_categories = row.categories""",
            {
                "generation": generation,
                "rows": [
                    {"ref": ref, "categories": sorted(categories)}
                    for ref, categories in evidence_categories.items()
                ],
            },
        )
    if metrics:
        storage.add_vectors(
            [row["ref"] for row in metrics.values()],
            [_metric_vector_text({**row, "ref": ref}) for ref, row in metrics.items()],
            [
                {
                    **row,
                    "scope": "metrics",
                    "evidence_categories": sorted(
                        evidence_categories.get(row["ref"], ())
                    ),
                }
                for row in metrics.values()
            ],
        )
    if concepts:
        storage.add_vectors(
            [row["ref"] for row in concepts.values()],
            [vector_text(row) for row in concepts.values()],
            [{**row, "scope": "concepts"} for row in concepts.values()],
        )
    return StageResult(
        counts={
            "concept": len(concepts),
            "metric_definition": len(metrics),
            "maps_to_edge": len(maps_to),
            "referenced_by_edge": referenced_by,
            "has_metric_edge": len(has_metric),
            "depends_on_edge": len(depends_on),
            "concept_dangling_maps_to": dangling,
            "concept_duplicate_maps_to": duplicate,
            "concept_dangling_references": dangling_references,
            "concept_duplicate_references": duplicate_references,
            "metric_definition_orphan": orphans,
        },
        warnings=warnings,
    )

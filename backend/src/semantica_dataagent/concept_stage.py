"""Write ontology nodes, relationships and Concept vectors for one generation."""

from .refs import bounded_ref
from .stage_contract import WRITE_BATCH_SIZE, StageResult

_WARNING_LIMIT = 20


def vector_text(item: dict) -> str:
    """Build deterministic embedding text for a Concept."""
    parts = [
        item.get("name"),
        item.get("description"),
        " ".join(sorted(s for s in (item.get("synonyms") or ()) if s)),
    ]
    return " ".join(part for part in parts if part).strip()


def vector_texts(records) -> list[str]:
    return [vector_text(record.data) for record in records if record.kind == "concept"]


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


def write(records, generation, storage):
    if storage.is_incremental and storage.all_records is not None:
        records = storage.all_records

    concepts, metrics, mappings = {}, {}, []
    for record in records:
        if record.kind not in {"concept", "metric_definition"}:
            continue
        row = {
            **record.data,
            "source_file": record.source_file,
            "source_key": record.source_key or record.source_file,
            "source_files": list(record.source_files),
            "build_id": storage.build_id,
        }
        ref = row["ref"]
        nodes = concepts if record.kind == "concept" else metrics
        if ref in concepts or ref in metrics:
            raise ValueError(f"Duplicate ontology ref: {ref}")
        row["ref"] = bounded_ref(ref)
        mappings.extend((ref, mapping) for mapping in row.pop("maps_to", ()))
        nodes[ref] = row
    if not concepts and not metrics:
        return StageResult()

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
            "has_metric_edge": len(has_metric),
            "concept_dangling_maps_to": dangling,
            "concept_duplicate_maps_to": duplicate,
            "metric_definition_orphan": orphans,
        },
        warnings=warnings,
    )

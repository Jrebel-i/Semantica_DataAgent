"""Append document structure and searchable chunks to the current generation."""

from bisect import bisect_right
from dataclasses import asdict

from .markdown import chunks, doc_ref, section_instances, table_name
from .provenance import graph_properties
from .relationships import link_document_sections, link_table_documents
from .stage_contract import StageResult


def _vector_text(section: str, content: str) -> str:
    return f"{section}\n{content}" if section else content


def vector_texts(records) -> list[str]:
    """Return embedding texts for all non-index document chunks."""
    texts = []
    for r in records:
        if r.kind == "document" and r.data.get("path") != "index.md":
            for part in chunks(r.data["content"]):
                texts.append(_vector_text(" / ".join(part["section"]), part["content"]))
    return texts


def write(records, generation, storage):
    from .refs import bounded_ref

    truncations = {}
    docs = [
        {
            **graph_properties(r.data),
            "source_file": r.source_file,
            "source_key": r.source_key or r.source_file,
            "source_files": list(r.source_files),
            "build_id": storage.build_id,
        }
        for r in records
        if r.kind == "document"
    ]
    keys = [(d["category"], d["path"]) for d in docs]
    if len(keys) != len(set(keys)):
        raise ValueError("Duplicate document path")
    categories = sorted({d["category"] for d in docs})
    rows, parts, links, sections = [], [], [], []
    for d in docs:
        ref = doc_ref(d["category"], d["path"], truncations)
        index = d["path"] == "index.md"
        rows.append(
            {**d, "ref": ref, "generated": d.get("generated", False), "is_index": index}
        )
        instances = section_instances(ref, d["content"])
        instance_refs = [instance.ref for instance in instances]
        starts = [instance.line_start for instance in instances]
        sections.extend(
            {
                **asdict(instance),
                "section_path": list(instance.section_path),
                "ref": instance_ref,
                "build_id": storage.build_id,
            }
            for instance, instance_ref in zip(instances, instance_refs, strict=True)
        )
        if not index:
            for number, part in enumerate(chunks(d["content"])):
                parts.append(
                    {
                        **part,
                        "section": " / ".join(part["section"]),
                        "ref": bounded_ref(f"{ref}#chunk-{number + 1}", truncations),
                        "doc_id": ref,
                        "section_ref": instance_refs[
                            bisect_right(starts, part["start_line"]) - 1
                        ],
                        "category": d["category"],
                        "generated": d.get("generated", False),
                        "path": d["path"],
                        "source_file": d["source_file"],
                        "source_key": d["source_key"],
                        "source_files": d["source_files"],
                        "build_id": d["build_id"],
                        "knowledge": d.get("knowledge"),
                        "knowledge_ref": d.get("knowledge_ref"),
                        "knowledge_refs": d.get("knowledge_refs"),
                    }
                )
            match = table_name(d["path"])
            if match:
                catalog, database, name = match if len(match) == 3 else ("", *match)
                links.append(
                    {
                        "ref": ref,
                        "catalog": catalog,
                        "database": database,
                        "name": name,
                    }
                )
    storage.execute(
        "UNWIND $rows AS row CREATE (d:SDAEntity:SDADocument) SET d = row, d.generation = $generation",
        {"generation": generation, "rows": rows},
    )
    storage.rebuilt_doc_refs.update(row["ref"] for row in rows)
    storage.execute(
        "UNWIND $rows AS row MATCH (d:SDADocument {generation:$generation, ref:row.doc_id}) CREATE (p:SDAEntity:SDAChunk) SET p = row, p.generation = $generation CREATE (d)-[:HAS_CHUNK]->(p)",
        {"generation": generation, "rows": parts},
    )
    link_document_sections(
        storage.execute, generation, sections, storage.previous_generation
    )
    link_table_documents(storage.execute, generation, links)
    for offset in range(0, len(parts), 4):
        batch = parts[offset : offset + 4]
        storage.add_vectors(
            [part["ref"] for part in batch],
            [_vector_text(part["section"], part["content"]) for part in batch],
            [{"scope": "docs", **part} for part in batch],
        )
    return StageResult(
        counts={
            "document": len(docs),
            "chunk": len(parts),
            "section": len(sections),
            "category": len(categories),
            **truncations,
        }
    )

"""Build and query the current generation of warehouse metadata."""

import hashlib
import json
import logging
import math
import os
import re
import shutil
import time
import uuid
from collections import Counter
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from contextvars import copy_context
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Literal, get_args
from urllib.parse import quote, unquote, urlsplit

import grpc
import numpy as np
from neo4j import GraphDatabase
from neo4j.exceptions import DatabaseUnavailable, ServiceUnavailable, SessionExpired
from pymilvus import MilvusClient, utility
from pymilvus.client.types import Status
from pymilvus.exceptions import (
    ConnectError,
    ErrorCode,
    MilvusException,
    MilvusUnavailableException,
)
from semantica.graph_store import GraphStore
from semantica.vector_store.milvus_store import MilvusStore
from sqlalchemy import text

from . import knowledge_fulltext, project_context, rerank_client, rerank_config
from .canonical import KINDS, Record
from .db import (
    Build,
    GenerationPointer,
    KnowledgeGeneration,
    MigrationGenerationState,
    Project,
    generation_pointer,
    sessions,
)
from .embedding_client import EmbeddingStats
from .embedding_client import embed as embedding_embed
from .filters import filter_ontology, filter_source_records, get_filters
from .plugins import configured
from .refs import bounded_ref
from .relationship_identity import relationship_ref
from .stage_contract import delete_batches
from .storage_errors import StorageUnavailable

logger = logging.getLogger(__name__)

_ONTOLOGY_KINDS = {"concept", "metric_definition"}


def hash_difference(previous, current):
    old, new = set(previous), set(current)
    return {
        "added": new - old,
        "changed": {path for path in old & new if previous[path] != current[path]},
        "deleted": old - new,
    }


def _entity_ref(record):
    if record.kind in {"table", "field"}:
        return reference(record.kind, record.data)
    if record.kind == "document":
        from .markdown import doc_ref

        return doc_ref(record.data["category"], record.data["path"])
    if record.kind == "task":
        return bounded_ref("task:" + quote(record.data["name"], safe=""))
    if record.kind in _ONTOLOGY_KINDS:
        return bounded_ref(record.data["ref"])
    return None


def incremental_plan(records, changes):
    selected = changes["added"] | changes["changed"] | changes.get("deleted", set())
    return [
        record
        for record in records
        if (record.source_key or record.source_file) in selected
        or record.source_file in selected
        or selected.intersection(record.source_files)
    ]


def source_file_difference(previous, current, previous_generated, current_generated):
    return hash_difference(
        {k: v for k, v in previous.items() if k not in previous_generated},
        {k: v for k, v in current.items() if k not in current_generated},
    )


def canonical_markdown_hash(data: bytes) -> str:
    """Hash UTF-8 Markdown bytes with a consistent BOM and newline policy."""
    normalized = data.removeprefix(b"\xef\xbb\xbf").replace(b"\r\n", b"\n")
    return hashlib.sha256(normalized.replace(b"\r", b"\n")).hexdigest()


def generated_origin_manifest(records, build_id: int) -> dict:
    from .markdown import doc_ref
    from .semantic_overrides import OVERRIDE_METRICS_SOURCE_KEY

    origins = {}
    for record in records:
        if (
            record.kind != "document"
            or not record.data.get("generated")
            or not record.source_key
        ):
            continue
        key = record.source_key
        if key == OVERRIDE_METRICS_SOURCE_KEY:
            kind = "semantic_override"
        elif "/__derived__/" in key:
            kind = "source_adapter"
        else:
            kind = "markdown_index"
        origins[key] = {
            "origin_kind": kind,
            "origin_id": key,
            "version": build_id,
            "canonical_byte_hash": canonical_markdown_hash(
                record.data["content"].encode("utf-8")
            ),
            "source_key": key,
            "derived_path": record.data["path"],
        }
    hashes = {origin["canonical_byte_hash"] for origin in origins.values()}
    excluded_refs = sorted(
        {
            doc_ref(record.data["category"], record.data["path"])
            for record in records
            if hashes
            and record.kind == "document"
            and not record.data.get("generated")
            and canonical_markdown_hash(record.data["content"].encode("utf-8"))
            in hashes
        }
    )
    return {"origins": list(origins.values()), "excluded_document_refs": excluded_refs}


def published_generated_origins(project_id: str, generation: str | None = None) -> dict:
    """Read the provenance of the requested or active published generation."""
    with sessions()() as db:
        if generation is None:
            pointer = generation_pointer(db, project_id)
            generation = pointer.generation if pointer else None
        if generation is None:
            return {}
        row = db.get(KnowledgeGeneration, generation)
        if row is None or project_context.generation_access_error(row, project_id):
            return {}
        build = project_context.successful_generation_build(db, row)
        if build is None:
            return {}
        if build.generated_origin_manifest is not None:
            return json.loads(build.generated_origin_manifest)
        generated_keys = json.loads(build.generated_files or "[]")
        build_id = build.id
    if not generated_keys:
        return {}
    return _backfill_generated_origin_manifest(
        project_id, generation, build_id, generated_keys
    )


def _backfill_generated_origin_manifest(
    project_id: str, generation: str, build_id: int, generated_keys: list[str]
) -> dict:
    """Recover pre-0077 origins from the rendered documents of a published build."""
    values = project_context.with_generation(
        project_context.current_project(project_id).values, generation
    )
    documents = execute(
        read_graph(values),
        """
        MATCH (d:SDADocument {generation:$generation})
        WHERE NOT coalesce(d.generated, false) OR d.source_key IN $generated_keys
        RETURN d.category AS category, d.path AS path, d.content AS content,
               d.source_file AS source_file, d.source_key AS source_key,
               coalesce(d.generated, false) AS generated
        """,
        {"generation": generation, "generated_keys": generated_keys},
    )
    records = [
        Record(
            "document",
            {
                "category": row["category"],
                "path": row["path"],
                "content": row["content"],
                "generated": row["generated"],
            },
            row["source_file"],
            row["source_key"],
        )
        for row in documents
    ]
    manifest = generated_origin_manifest(records, build_id)
    if {origin["source_key"] for origin in manifest["origins"]} != set(generated_keys):
        raise StorageUnavailable("Published generated documents are unavailable")
    with sessions().begin() as db:
        build = db.get(Build, build_id)
        if build is not None and build.generated_origin_manifest is None:
            build.generated_origin_manifest = json.dumps(
                manifest, sort_keys=True, ensure_ascii=False
            )
    return manifest


def document_manifest(records, hashes, generated):
    """Return the handwritten Markdown manifest for one successful read.

    Generated indexes and adapter-owned derived documents are not source
    documents. Only real ``.md`` files reported by the adapters participate.
    """
    manifest = {}
    for record in records:
        if record.kind != "document":
            continue
        source_file = record.source_file
        source_key = record.source_key or source_file
        if (
            not source_file
            or not source_file.lower().endswith(".md")
            or source_key in generated
            or record.data.get("generated")
            or source_key.startswith("overrides/__derived__/")
        ):
            continue
        digest = hashes.get(source_file)
        if not digest:
            continue
        from .markdown import doc_ref

        manifest[source_file] = {
            "doc_ref": doc_ref(record.data["category"], record.data["path"]),
            "sha256": digest,
        }
    return dict(sorted(manifest.items()))


def legacy_document_manifest(hashes, generated, markdown_roots=()):
    """Best-effort manifest for builds published before source_manifest existed."""
    from .markdown import doc_ref

    roots = sorted(
        {
            str(root).strip("/")
            for root in markdown_roots
            if isinstance(root, str) and str(root).strip("/")
        },
        key=len,
        reverse=True,
    )
    manifest = {}
    for source_file, digest in sorted(hashes.items()):
        if (
            not source_file.lower().endswith(".md")
            or source_file in generated
            or source_file.startswith("overrides/__derived__/")
        ):
            continue
        relative = None
        for root in roots:
            prefix = root + "/"
            if source_file.startswith(prefix):
                relative = source_file[len(prefix) :]
                break
        if relative is None:
            parts = source_file.split("/")
            relative = "/".join(parts[1:]) if len(parts) > 1 else source_file
        parts = relative.split("/")
        if len(parts) < 2:
            continue
        category, path = parts[0], "/".join(parts[1:])
        manifest[source_file] = {
            "doc_ref": doc_ref(category, path),
            "sha256": digest,
        }
    return manifest


def markdown_roots_present(directory, plugins):
    """Whether every enabled Markdown adapter root is still present.

    A missing root is indistinguishable from "all documents deleted" once the
    adapter returns an empty result, so deletion classification must not trust
    it. Adapter read errors already abort the build before publication.
    """
    for category, plugin, enabled, parameters in plugins:
        if category != "source" or not enabled:
            continue
        if getattr(plugin, "id", None) != "markdown":
            continue
        path = (parameters or {}).get("path", "knowledge")
        if not (directory / path).is_dir():
            return False
    return True


_UNKNOWN_MANIFEST = object()


def _previous_document_manifest(previous, markdown_roots):
    if previous is None:
        return None
    source_manifest = previous.get("source_manifest")
    if source_manifest:
        try:
            parsed = json.loads(source_manifest)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            return parsed
    hashes = {}
    source_hashes = previous.get("source_hashes")
    if source_hashes:
        try:
            hashes = json.loads(source_hashes)
        except (TypeError, ValueError):
            return _UNKNOWN_MANIFEST
    if not isinstance(hashes, dict):
        return _UNKNOWN_MANIFEST
    generated = set()
    generated_files = previous.get("generated_files")
    if generated_files:
        try:
            generated = set(json.loads(generated_files))
        except (TypeError, ValueError):
            return _UNKNOWN_MANIFEST
    return legacy_document_manifest(hashes, generated, markdown_roots)


def _manifest_event(
    source_file, entry, change_type, *, old_source_file=None, old_entry=None
):
    event = {
        "change_type": change_type,
        "source_file": source_file,
        "doc_ref": entry["doc_ref"],
        "sha256": entry["sha256"],
    }
    if old_source_file is not None:
        event["old_source_file"] = old_source_file
        event["old_doc_ref"] = old_entry["doc_ref"]
    return event


def classify_document_changes(
    previous,
    current,
    *,
    baseline=False,
    deletions_trusted=True,
    manifest_unknown=False,
):
    """Classify adjacent published manifests into A/M/D/R events.

    Rename is deliberately conservative: the content hash must occur exactly
    once in both complete manifests, so copies and rename-plus-edit stay A/D.
    """
    previous = previous or {}
    current = current or {}
    changes = {
        "baseline": bool(baseline),
        "added": [],
        "modified": [],
        "deleted": [],
        "renamed": [],
        "pending_review": [],
        "deletion_skip_reason": None,
    }
    if baseline:
        changes["added"] = [
            _manifest_event(path, entry, "A") for path, entry in sorted(current.items())
        ]
        changes["deletion_skip_reason"] = "baseline"
        return changes
    if manifest_unknown:
        # A failed parse is unknown, not an empty manifest. Do not invent
        # additions or deletions from data we could not reconstruct.
        changes["deletion_skip_reason"] = "unreadable_previous_manifest"
        return changes

    old_paths = set(previous)
    new_paths = set(current)
    added = new_paths - old_paths
    deleted = old_paths - new_paths
    modified = {
        path
        for path in old_paths & new_paths
        if previous[path]["sha256"] != current[path]["sha256"]
    }
    changes["modified"] = [
        _manifest_event(path, current[path], "M") for path in sorted(modified)
    ]

    if not deletions_trusted:
        changes["added"] = [
            _manifest_event(path, current[path], "A") for path in sorted(added)
        ]
        changes["deletion_skip_reason"] = "untrusted_reader_or_config"
        return changes

    old_by_hash = {}
    new_by_hash = {}
    for path, entry in previous.items():
        old_by_hash.setdefault(entry["sha256"], []).append(path)
    for path, entry in current.items():
        new_by_hash.setdefault(entry["sha256"], []).append(path)

    renamed_new = set()
    renamed_old = set()
    for digest in sorted(set(old_by_hash) & set(new_by_hash)):
        old_group = old_by_hash[digest]
        new_group = new_by_hash[digest]
        old = old_group[0]
        new = new_group[0]
        if (
            len(old_group) == 1
            and len(new_group) == 1
            and old in deleted
            and new in added
        ):
            changes["renamed"].append(
                _manifest_event(
                    new,
                    current[new],
                    "R",
                    old_source_file=old,
                    old_entry=previous[old],
                )
            )
            renamed_old.add(old)
            renamed_new.add(new)
        elif set(old_group) & deleted and set(new_group) & added:
            changes["pending_review"].append(
                {
                    "sha256": digest,
                    "deleted": sorted(set(old_group) & deleted),
                    "added": sorted(set(new_group) & added),
                }
            )

    changes["added"] = [
        _manifest_event(path, current[path], "A")
        for path in sorted(added - renamed_new)
    ]
    changes["deleted"] = [
        _manifest_event(path, previous[path], "D")
        for path in sorted(deleted - renamed_old)
    ]
    changes["renamed"].sort(key=lambda event: event["source_file"])
    changes["pending_review"].sort(key=lambda item: item["sha256"])
    return changes


def rewrite_document_refs(records, aliases):
    """Follow document rename aliases through concept references and evidence."""
    if not aliases:
        return records

    def resolve(doc_ref):
        seen = set()
        while doc_ref in aliases and doc_ref not in seen:
            seen.add(doc_ref)
            doc_ref = aliases[doc_ref]
        return doc_ref

    rewritten = []
    for record in records:
        if record.kind not in _ONTOLOGY_KINDS:
            rewritten.append(record)
            continue
        data = record.data
        changed = False
        if record.kind == "concept" and data.get("references"):
            references = [resolve(ref) for ref in data["references"]]
            if references != data["references"]:
                data = {**data, "references": references}
                changed = True
        if data.get("evidence"):
            evidence = [
                {**entry, "doc_ref": resolve(entry["doc_ref"])}
                if isinstance(entry, Mapping) and "doc_ref" in entry
                else entry
                for entry in data["evidence"]
            ]
            if evidence != data["evidence"]:
                data = {**data, "evidence": evidence}
                changed = True
        rewritten.append(replace(record, data=data) if changed else record)
    return rewritten


DEFAULT_INCREMENTAL_FALLBACK_THRESHOLD = 0.20


def _incremental_fallback_threshold(values: Mapping[str, object]) -> float:
    raw = values.get("incremental_fallback_threshold")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        for env_key in (
            "DATAAGENT_INCREMENTAL_FALLBACK_THRESHOLD",
            "INCREMENTAL_FALLBACK_THRESHOLD",
            "incremental_fallback_threshold",
        ):
            env_val = os.environ.get(env_key)
            if env_val is not None and env_val.strip():
                raw = env_val
                break
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_INCREMENTAL_FALLBACK_THRESHOLD
    try:
        parsed = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_INCREMENTAL_FALLBACK_THRESHOLD
    if not math.isfinite(parsed):
        return DEFAULT_INCREMENTAL_FALLBACK_THRESHOLD
    return max(0.0, min(1.0, parsed))


def _record_provenance_label(record) -> str:
    src = record.source_file or "<unknown>"
    parts = src.split("/")
    if len(parts) >= 3 and parts[0] in {"ossie", "pulls"}:
        return f"instance {parts[1]!r} ({src})"
    return src


def _record_identifier(record) -> str:
    data = record.data
    if record.kind == "table":
        return ".".join(
            p for p in (data.get("catalog") or "", data["database"], data["name"]) if p
        )
    if record.kind == "field":
        return ".".join(
            p
            for p in (
                data.get("catalog") or "",
                data["database"],
                data["table"],
                data["name"],
            )
            if p
        )
    if record.kind == "task":
        return str(data["name"])
    if record.kind == "document":
        return f"{data['category']}/{data['path']}"
    if record.kind in _ONTOLOGY_KINDS:
        return data["ref"]
    if record.kind == "relationship":
        from_full = ".".join(
            p
            for p in (
                data.get("from_catalog") or "",
                data["from_database"],
                data["from_table"],
            )
            if p
        )
        to_full = ".".join(
            p
            for p in (
                data.get("to_catalog") or "",
                data["to_database"],
                data["to_table"],
            )
            if p
        )
        return f"{from_full}->{to_full}:{data['name']}"
    return record.kind


def _canonical_sha256(payload) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _record_snapshot(record) -> dict:
    return {
        "data": record.data,
        "source_file": record.source_file,
        "source_key": record.source_key,
        "source_files": list(record.source_files),
    }


def _table_entity_key(data: Mapping) -> str:
    table_data = (
        {
            "catalog": data.get("catalog"),
            "database": data["database"],
            "name": data["name"],
        }
        if "table" not in data
        else {
            "catalog": data.get("catalog"),
            "database": data["database"],
            "name": data["table"],
        }
    )
    return reference("table", table_data)


def _dim_table_entity_key(database: str, table: str, catalog: str = "") -> str:
    parts = (catalog, database, table) if catalog else (database, table)
    return "dim_table:" + ".".join(
        quote(part, safe="").replace(".", "%2E") for part in parts
    )


def _dim_table_key(data):
    return (data.get("catalog") or "", data["database"], data["table"])


def _resolve_legacy_dimensions(records):
    catalogs = {}
    project_catalogs = set()
    for record in records:
        if record.kind in {"table", "field"}:
            project_catalogs.add(record.data.get("catalog") or "")
        if record.kind == "field":
            data = record.data
            catalogs.setdefault((data["database"], data["table"]), set()).add(
                data.get("catalog") or ""
            )
    result, ambiguous = [], set()
    for record in records:
        data = record.data
        if (
            record.kind == "dimension_value"
            and data.get("catalog")
            and project_catalogs == {data["catalog"]}
        ):
            record = replace(record, data={**data, "_legacy_ref": True})
        if record.kind == "dimension_value" and not data.get("catalog"):
            key = (data["database"], data["table"])
            choices = catalogs.get(key, set())
            if len(choices) > 1:
                ambiguous.add(key)
                record = replace(record, data={**data, "_ambiguous_catalog": True})
            elif len(choices) == 1 and (catalog := next(iter(choices))):
                record = replace(
                    record, data={**data, "catalog": catalog, "_legacy_ref": True}
                )
        result.append(record)
    return result, ambiguous


def _normalize_dim_table(table):
    return tuple(table) if len(table) == 3 else ("", *table)


def compute_entity_hashes(records) -> dict[str, str]:
    """Compute deterministic SHA-256 content hashes per canonical entity unit."""
    tables_by_key: dict[str, object] = {}
    fields_by_table: dict[str, list] = {}
    dim_groups: dict[tuple[str, str, str], list] = {}
    lineage_groups: dict[str, list] = {}
    column_lineage_groups: dict[str, list] = {}
    hashes: dict[str, str] = {}

    for record in records:
        data = record.data
        if record.kind == "table":
            tables_by_key[_table_entity_key(data)] = record
        elif record.kind == "field":
            fields_by_table.setdefault(_table_entity_key(data), []).append(record)
        elif record.kind == "task":
            hashes[f"task:{data['name']}"] = _canonical_sha256(_record_snapshot(record))
        elif record.kind == "dimension_value":
            dim_groups.setdefault(_dim_table_key(data), []).append(record)
        elif record.kind == "document":
            hashes[f"document:{data['category']}/{data['path']}"] = _canonical_sha256(
                _record_snapshot(record)
            )
        elif record.kind in _ONTOLOGY_KINDS:
            snapshot = _record_snapshot(record)
            if record.kind == "concept":
                # Aliases and edges have no positional meaning.
                concept = data.copy()
                if "synonyms" in concept:
                    concept["synonyms"] = sorted(concept["synonyms"])
                if "maps_to" in concept:
                    concept["maps_to"] = sorted(
                        concept["maps_to"],
                        key=lambda mapping: json.dumps(mapping, sort_keys=True),
                    )
                if "references" in concept:
                    concept["references"] = sorted(concept["references"])
                snapshot["data"] = concept
            hashes[data["ref"]] = _canonical_sha256(snapshot)
        elif record.kind == "relationship":
            hashes[reference("relationship", data)] = _canonical_sha256(
                _record_snapshot(record)
            )
        elif record.kind == "lineage":
            key = f"lineage:{data.get('task_id', '')}:{data['upstream']}:{data['downstream']}"
            lineage_groups.setdefault(key, []).append(record)
        elif record.kind == "column_lineage":
            key = (
                f"column_lineage:{data.get('task_id', '')}:"
                f"{data['upstream_table']}.{data['upstream_field']}:"
                f"{data['downstream_table']}.{data['downstream_field']}"
            )
            column_lineage_groups.setdefault(key, []).append(record)

    for table_key in sorted(set(tables_by_key) | set(fields_by_table)):
        table_rec = tables_by_key.get(table_key)
        field_recs = sorted(
            fields_by_table.get(table_key, []), key=lambda r: r.data["name"]
        )
        hashes[table_key] = _canonical_sha256(
            {
                "table": _record_snapshot(table_rec) if table_rec is not None else None,
                "fields": [_record_snapshot(f) for f in field_recs],
            }
        )

    for (catalog, db_name, tbl_name), group in sorted(dim_groups.items()):
        sorted_group = sorted(
            group,
            key=lambda r: (
                r.data["field"],
                r.data["value"],
                str(r.data.get("row_id") or ""),
            ),
        )
        hashes[_dim_table_entity_key(db_name, tbl_name, catalog)] = _canonical_sha256(
            [_record_snapshot(r) for r in sorted_group]
        )

    for key, group in sorted(lineage_groups.items()):
        sorted_group = sorted(
            group,
            key=lambda r: (
                r.data.get("evidence", ""),
                r.data.get("parse_status", ""),
                r.source_file or "",
            ),
        )
        hashes[key] = _canonical_sha256([_record_snapshot(r) for r in sorted_group])

    for key, group in sorted(column_lineage_groups.items()):
        sorted_group = sorted(group, key=lambda r: r.source_file or "")
        hashes[key] = _canonical_sha256([_record_snapshot(r) for r in sorted_group])

    return hashes


def _dim_tables_from_entities(entities: set[str]) -> set[tuple[str, str, str]]:
    result: set[tuple[str, str, str]] = set()
    for key in entities:
        if key.startswith("dim_table:"):
            rest = key[len("dim_table:") :]
            parts = tuple(unquote(part) for part in rest.split("."))
            if len(parts) in (2, 3):
                result.add(_normalize_dim_table(parts))
    return result


def select_incremental_records(
    records, touched_entities: set[str], dirty_tables: set[tuple[str, str, str]] = ()
):
    """Select only canonical records belonging to added/changed/dirty entity units."""
    touched_table_refs = {k for k in touched_entities if k.startswith("table:")}
    touched_task_names = {
        k[len("task:") :] for k in touched_entities if k.startswith("task:")
    }
    touched_dim_tables = {
        _normalize_dim_table(t) for t in dirty_tables
    } | _dim_tables_from_entities(touched_entities)
    touched_doc_keys = {k for k in touched_entities if k.startswith("document:")}
    touched_rel_refs = {k for k in touched_entities if k.startswith("relationship:")}
    has_touched_lineage = any(k.startswith("lineage:") for k in touched_entities)
    has_touched_column_lineage = any(
        k.startswith("column_lineage:") for k in touched_entities
    )

    selected = []
    for record in records:
        data = record.data
        if record.kind in {"table", "field"}:
            if _table_entity_key(data) in touched_table_refs:
                selected.append(record)
        elif record.kind == "task":
            if data["name"] in touched_task_names:
                selected.append(record)
        elif record.kind == "dimension_value":
            if _dim_table_key(data) in touched_dim_tables:
                selected.append(record)
        elif record.kind == "document":
            if f"document:{data['category']}/{data['path']}" in touched_doc_keys:
                selected.append(record)
        elif record.kind in _ONTOLOGY_KINDS:
            if data["ref"] in touched_entities:
                selected.append(record)
        elif record.kind == "relationship":
            if reference("relationship", data) in touched_rel_refs:
                selected.append(record)
        elif (record.kind == "lineage" and has_touched_lineage) or (
            record.kind == "column_lineage" and has_touched_column_lineage
        ):
            selected.append(record)
    return selected


def validate_records(records):
    from .concept_stage import evidence_line_errors

    fields = {
        "table": ("database", "name"),
        "field": ("database", "table", "name"),
        "task": ("name",),
        "document": ("category", "path"),
        "concept": ("ref",),
        "metric_definition": ("ref",),
    }
    seen = {}
    for record in records:
        data = record.data
        if record.kind in _ONTOLOGY_KINDS and (errors := evidence_line_errors(data)):
            raise ValueError(f"{data['ref']}: {errors[0]}")
        if record.kind == "relationship":
            from_cols = data.get("from_columns") or []
            to_cols = data.get("to_columns") or []
            if not from_cols or len(from_cols) != len(to_cols):
                raise ValueError(
                    f"Relationship {data['name']} has mismatched column counts"
                )
            key = (record.kind, reference(record.kind, data))
        elif record.kind in fields:
            prefix = (
                (data.get("catalog") or "",)
                if record.kind in {"table", "field"}
                else ()
            )
            key = (
                record.kind,
                *prefix,
                *(data[field] for field in fields[record.kind]),
            )
        else:
            continue
        if key in seen:
            prev = seen[key]
            raise ValueError(
                f"Duplicate {record.kind} reference {_record_identifier(record)!r}: "
                f"{_record_provenance_label(prev)} vs {_record_provenance_label(record)}"
            )
        seen[key] = record

    for record in seen.values():
        if record.kind != "metric_definition":
            continue
        dependencies = record.data.get("dependencies", {})
        for ref in dependencies.get("relationship_refs", ()):
            if ("relationship", ref) not in seen:
                raise ValueError(
                    f"{_record_provenance_label(record)}: "
                    f"metric {record.data['ref']} has dangling relationship {ref!r}"
                )


def settings(project_id=None):
    """Return global settings plus the current project's project-level values."""
    return project_context.current_project(project_id).values


def _project_settings(project_id=None):
    if project_id in (None, project_context.DEFAULT_PROJECT_ID):
        return settings()
    return settings(project_id)


def _close_quietly(resource):
    if resource is None:
        return
    for name in ("close", "disconnect"):
        close = getattr(resource, name, None)
        if callable(close):
            with suppress(Exception):
                close()
            return


def _neo4j_unreachable(values):
    driver = None
    try:
        driver = GraphDatabase.driver(
            values["neo4j_uri"],
            auth=(values["neo4j_user"], values["neo4j_password"]),
            connection_timeout=2,
        )
        driver.verify_connectivity()
    except (
        ServiceUnavailable,
        SessionExpired,
        DatabaseUnavailable,
        OSError,
        TimeoutError,
    ):
        return True
    except Exception:  # noqa: BLE001 - any other failure is not a connectivity outage
        return False
    finally:
        _close_quietly(driver)
    return False


_GRPC_UNAVAILABLE = {
    grpc.StatusCode.UNAVAILABLE,
    grpc.StatusCode.DEADLINE_EXCEEDED,
}


def _milvus_code(exc):
    code = getattr(exc, "code", None)
    if callable(code):
        with suppress(Exception):
            code = code()
    return code


def _milvus_unavailable(exc):
    if isinstance(
        exc,
        (
            TimeoutError,
            ConnectionError,
            ConnectError,
            MilvusUnavailableException,
        ),
    ):
        return True
    if isinstance(exc, MilvusException):
        code = _milvus_code(exc)
        if code == Status.CONNECT_FAILED or code in _GRPC_UNAVAILABLE:
            return True
    if isinstance(exc, grpc.RpcError):
        with suppress(Exception):
            return exc.code() in _GRPC_UNAVAILABLE
    return False


def _collection_missing(exc):
    if (
        not isinstance(exc, MilvusException)
        or _milvus_code(exc) != ErrorCode.COLLECTION_NOT_FOUND
    ):
        return False
    message = getattr(exc, "message", "")
    return "collection not found" in str(message).lower()


def _unavailable(exc):
    """Return True when the failure chain shows a service that cannot be reached."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(
            exc,
            (
                ServiceUnavailable,
                SessionExpired,
                DatabaseUnavailable,
                OSError,
                TimeoutError,
            ),
        ):
            return True
        if _milvus_unavailable(exc):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _neo4j_reachable(store):
    """Ask the live driver whether Neo4j can still be reached."""
    driver = getattr(getattr(store, "_store_backend", None), "_driver", None)
    verify = getattr(driver, "verify_connectivity", None)
    if not callable(verify):
        return True
    try:
        return verify() is not False
    except Exception:  # noqa: BLE001 - a failed probe means the store is unreachable
        return False


def graph(values):
    store = GraphStore(
        backend="neo4j",
        uri=values["neo4j_uri"],
        user=values["neo4j_user"],
        password=values["neo4j_password"],
    )
    try:
        store.connect()
    except Exception as exc:
        _close_quietly(store)
        if not _unavailable(exc) and not _neo4j_unreachable(values):
            raise
        raise StorageUnavailable("Neo4j storage is unavailable") from exc
    return store


_read_lock = Lock()
_read_graphs = {}
_read_vectors = {}


def _reader(cache, key, factory):
    with _read_lock:
        existing = cache.get(key)
    if existing is not None:
        return existing
    created = factory()
    with _read_lock:
        existing = cache.setdefault(key, created)
    if existing is not created:
        created.close()
    return existing


class _EmptyGraph:
    """Graph reads for a project without a readable generation."""

    def execute_query(self, _query, _parameters):
        return {"success": True, "records": []}


def read_graph(values, *, require_readable: bool = False):
    project = project_context.from_values(values)
    if not project_context.generation_is_readable(
        project.project_id, project.generation
    ):
        if require_readable:
            raise StorageUnavailable("Knowledge generation is not readable")
        return _EmptyGraph()
    return _read_graph(values)


def _read_graph(values):
    key = (values["neo4j_uri"], values["neo4j_user"], values["neo4j_password"])
    return _reader(_read_graphs, key, lambda: graph(values))


def read_vectors(values):
    key = (values["milvus_uri"], collection_name(values))

    def connect():
        client = None
        try:
            client = MilvusClient(uri=key[0])
            client.load_collection(key[1])
        except Exception as exc:
            _close_quietly(client)
            if not _unavailable(exc):
                raise
            raise StorageUnavailable("Milvus storage is unavailable") from exc
        return client

    return _reader(_read_vectors, key, connect)


def close_readers():
    with _read_lock:
        readers = list(_read_graphs.values()) + list(_read_vectors.values())
        _read_graphs.clear()
        _read_vectors.clear()
    for reader in readers:
        reader.close()


def evict_vector_reader(values) -> None:
    """Evict and close a cached Milvus read handle for a generation."""
    key = (values.get("milvus_uri"), collection_name(values))
    with _read_lock:
        reader = _read_vectors.pop(key, None)
    if reader is not None:
        _close_quietly(reader)


def evict_project_vector_readers(project_id: str) -> None:
    """Evict all cached Milvus read handles belonging to a project."""
    prefix = project_context.STORAGE_PREFIX + project_id + "_"
    evicted = []
    with _read_lock:
        for key in list(_read_vectors):
            if str(key[1]).startswith(prefix):
                evicted.append(_read_vectors.pop(key))
    for reader in evicted:
        _close_quietly(reader)


_round_trip_lock = Lock()
_round_trips = {"neo4j": 0, "milvus": 0, "embedding": 0}


def round_trip_counts():
    with _round_trip_lock:
        return dict(_round_trips)


def _count_round_trip(kind):
    with _round_trip_lock:
        _round_trips[kind] += 1


def execute(store, query, parameters):
    if isinstance(store, _EmptyGraph):
        return []
    _count_round_trip("neo4j")
    try:
        result = store.execute_query(query, parameters)
    except Exception as exc:
        if not _unavailable(exc) and _neo4j_reachable(store):
            raise
        raise StorageUnavailable("Neo4j storage is unavailable") from exc
    if not result.get("success"):
        raise RuntimeError("Graph query failed")
    return result["records"]


_EVIDENCE_OWNERS = """
MATCH (e:SDAEvidence {generation:$generation, project_id:$project_id})
WHERE e.doc_ref IN $doc_refs
OPTIONAL MATCH (owner:SDAEntity {generation:$generation, project_id:$project_id})
WHERE owner.ref = e.owner_ref
RETURN DISTINCT e.owner_ref AS owner_ref, e.doc_ref AS doc_ref, owner.name AS name
"""


def evidence_owners(values, generation, project_id, doc_refs):
    """Owners whose evidence declarations point at the given deleted documents."""
    refs = [ref for ref in doc_refs if isinstance(ref, str) and ref]
    if not refs:
        return {}
    store = graph(values)
    try:
        rows = execute(
            store,
            _EVIDENCE_OWNERS,
            {
                "generation": generation,
                "project_id": project_id,
                "doc_refs": refs,
            },
        )
    finally:
        store.close()
    owners: dict[str, list[dict]] = {ref: [] for ref in refs}
    for row in rows:
        owner_ref = row.get("owner_ref")
        doc_ref = row.get("doc_ref")
        if not isinstance(owner_ref, str) or doc_ref not in owners:
            continue
        kind, _, slug = owner_ref.partition(":")
        if kind not in {"concept", "metric"} or not slug:
            continue
        entry = {
            "owner_ref": owner_ref,
            "owner_kind": kind,
            "name": row.get("name") or slug,
        }
        if entry not in owners[doc_ref]:
            owners[doc_ref].append(entry)
    return owners


KnownCardinality = Literal["one_to_one", "one_to_many", "many_to_one", "many_to_many"]
KNOWN_CARDINALITIES = get_args(KnownCardinality)


def reverse_cardinality(cardinality: str) -> str:
    return {"one_to_many": "many_to_one", "many_to_one": "one_to_many"}.get(
        cardinality, cardinality
    )


def cardinality_review_item(edge):
    relation = edge["relationship"]
    return {
        "ref": relation["ref"],
        "from_ref": edge["left_ref"],
        "to_ref": edge["right_ref"],
        "from_columns": relation["from_columns"],
        "to_columns": relation["to_columns"],
        "cardinality": relation.get("cardinality") or "unknown",
        "cardinality_source": relation.get("cardinality_source"),
    }


def pending_relationship_cardinalities(scope, offset: int, limit: int) -> list[dict]:
    rows = execute(
        read_graph(scope.values),
        """MATCH (a:SDATable {generation:$generation})-[r:RELATES_TO]->
                 (b:SDATable {generation:$generation})
        WHERE r.ref IS NOT NULL AND (
            r.cardinality_source = 'probed' OR r.cardinality IS NULL
            OR NOT (r.cardinality IN $known)
        )
        RETURN a.ref AS left_ref, b.ref AS right_ref,
               r {.ref, .from_columns, .to_columns, .cardinality, .cardinality_source}
               AS relationship
        ORDER BY r.ref SKIP $offset LIMIT $limit""",
        {
            "generation": scope.generation,
            "known": list(KNOWN_CARDINALITIES),
            "offset": offset,
            "limit": limit,
        },
    )
    return [cardinality_review_item(row) for row in rows]


def declare_relationship_cardinalities(
    scope, declarations: list[dict]
) -> tuple[list[str], list[str]]:
    """Confirm pending edges as one batch while preserving known cardinalities."""
    rows = execute(
        read_graph(scope.values),
        """UNWIND $declarations AS declaration
        OPTIONAL MATCH (:SDATable {generation:$generation})
                       -[r:RELATES_TO {ref:declaration.ref}]->
                       (:SDATable {generation:$generation})
        WITH declaration, collect(r) AS edges
        ORDER BY declaration.ref
        WITH collect({declaration: declaration, edge: head(edges)}) AS matches,
             collect(CASE WHEN size(edges) <> 1 THEN declaration.ref END) AS unresolved
        WITH CASE WHEN size(unresolved) = 0 THEN matches ELSE [] END AS eligible, unresolved
        FOREACH (item IN eligible |
            FOREACH (edge IN [item.edge] | SET edge.cardinality = edge.cardinality)
        )
        WITH eligible, unresolved, [
            item IN eligible
            WHERE item.edge.cardinality IN $known
            AND coalesce(item.edge.cardinality_source, '') <> 'probed'
            AND NOT (
                coalesce(item.edge.cardinality_source, '') = 'declared'
                AND item.edge.cardinality = item.declaration.cardinality
            )
            | item.declaration.ref
        ] AS conflicts
        FOREACH (item IN CASE WHEN size(conflicts) = 0 THEN eligible ELSE [] END |
            FOREACH (edge IN [item.edge] |
                SET edge.cardinality = item.declaration.cardinality,
                    edge.cardinality_source = 'declared'
            )
        )
        RETURN unresolved, conflicts""",
        {
            "generation": scope.generation,
            "declarations": declarations,
            "known": list(KNOWN_CARDINALITIES),
        },
    )
    # The first SET takes the relationship lock before the check, including on retry.
    if not rows:
        return sorted(row["ref"] for row in declarations), []
    return sorted(rows[0]["unresolved"]), sorted(rows[0]["conflicts"])


def embed(values, texts, stats=None):
    _count_round_trip("embedding")
    return embedding_embed(values, texts, stats)


def collection_name(values):
    return project_context.from_values(values).collection_name()


_milvus_connection_lock = Lock()
_milvus_users = 0


def milvus(values):
    global _milvus_users
    uri = urlsplit(values["milvus_uri"])
    store = MilvusStore(
        host=uri.hostname, port=uri.port or (443 if uri.scheme == "https" else 19530)
    )
    with _milvus_connection_lock:
        try:
            store.connect(secure=uri.scheme == "https")
        except Exception as exc:
            if not _milvus_users:
                _close_quietly(getattr(store, "client", None))
            if not _unavailable(exc):
                raise
            raise StorageUnavailable("Milvus storage is unavailable") from exc
        _milvus_users += 1
    return store


def release_milvus(store):
    """Disconnect the shared default Milvus alias only after the last build."""
    global _milvus_users
    with _milvus_connection_lock:
        _milvus_users = max(0, _milvus_users - 1)
        if _milvus_users:
            return
        _close_quietly(getattr(store, "client", None))


def reference(kind, data, counts=None):
    if kind == "relationship":
        return relationship_ref(
            (data.get("from_catalog"), data["from_database"], data["from_table"]),
            (data.get("to_catalog"), data["to_database"], data["to_table"]),
            list(zip(data["from_columns"], data["to_columns"], strict=True)),
        )
    parts = ("database", "name") if kind == "table" else ("database", "table", "name")
    if data.get("catalog"):
        parts = ("catalog", *parts)
    key = ".".join(quote(str(data[k]), safe="").replace(".", "%2E") for k in parts)
    return bounded_ref(f"{kind}:{key}", counts)


def ensure_build_indexes(store):
    """Prepare lookup indexes before either kind of build touches graph data."""
    field = project_context.label("Field")
    table = project_context.label("Table")
    task = project_context.label("Task")
    document = project_context.label("Document")
    concept = project_context.label("Concept")
    metric_definition = project_context.label("MetricDefinition")
    entity = project_context.label("Entity")
    category = project_context.label("Category")
    lineage = project_context.label("LineageTable")
    indexes = (
        (
            project_context.index_name("evidence_document"),
            project_context.label("Evidence"),
            ("generation", "project_id", "doc_ref", "ref"),
        ),
        (
            project_context.index_name("field_generation_name"),
            field,
            ("generation", "name"),
        ),
        (
            project_context.index_name("field_generation_location"),
            field,
            ("generation", "database", "table", "name"),
        ),
        (
            project_context.index_name("field_generation_table"),
            field,
            ("generation", "database", "table"),
        ),
        (
            project_context.index_name("table_generation_location"),
            table,
            ("generation", "database", "name"),
        ),
        (
            project_context.index_name("table_generation_name"),
            table,
            ("generation", "name"),
        ),
        (
            project_context.index_name("task_generation_ref"),
            task,
            ("generation", "ref"),
        ),
        (
            project_context.index_name("document_generation_ref"),
            document,
            ("generation", "ref"),
        ),
        (
            project_context.index_name("document_generation_knowledge_ref"),
            document,
            ("generation", "knowledge_ref"),
        ),
        (
            project_context.index_name("concept_generation_ref"),
            concept,
            ("generation", "ref"),
        ),
        (
            project_context.index_name("concept_generation_name"),
            concept,
            ("generation", "name"),
        ),
        (
            project_context.index_name("metric_definition_generation_ref"),
            metric_definition,
            ("generation", "ref"),
        ),
        (
            project_context.index_name("metric_definition_generation_name"),
            metric_definition,
            ("generation", "name"),
        ),
        (
            project_context.index_name("entity_generation_ref"),
            entity,
            ("generation", "ref"),
        ),
        (project_context.index_name("entity_generation"), entity, ("generation",)),
        (
            project_context.index_name("category_generation_name"),
            category,
            ("generation", "name"),
        ),
        (
            project_context.index_name("lineage_generation_name"),
            lineage,
            ("generation", "name"),
        ),
    )
    for name, label, properties in indexes:
        columns = ", ".join(f"n.{prop}" for prop in properties)
        execute(
            store,
            f"CREATE INDEX {name} IF NOT EXISTS FOR (n:{label}) ON ({columns})",
            {},
        )
    execute(store, "CALL db.awaitIndexes(3600)", {})


@contextmanager
def build_storage(values, embedding_stats=None):
    """Initialize the generation once, then share append-only stage handles."""
    from .embedding_cache import open_embedding_cache
    from .stage_contract import StorageHandles

    stats = embedding_stats if embedding_stats is not None else EmbeddingStats()
    project = project_context.from_values(values)
    generation = project.generation
    model = values.get("embedding_model") or "model/bge-m3"
    cache = open_embedding_cache(values, model=model)
    dimension = cache.dimension if cache is not None and cache.enabled else None
    if dimension is None:
        dimension = len(embed(values, ["knowledge"], stats)[0])
        if cache is not None and cache.enabled:
            cache.remember_dimension(dimension)
    graph_store = graph(values)
    try:
        ensure_build_indexes(graph_store)
        vector_store = milvus(values)
        try:
            if values.get("_build_id"):
                with sessions().begin() as db:
                    build = db.get(Build, values["_build_id"])
                    if build.build_type != "incremental":
                        build.affected_files = json.dumps({"full_started": True})
            delete_batches(
                lambda query, params: execute(graph_store, query, params),
                "MATCH (n:SDAEntity {generation:$generation})",
                "n",
                {"generation": generation},
                detach=True,
            )
            name = collection_name(values)
            if utility.has_collection(name):
                utility.drop_collection(name)
            vector_store.create_collection(name, dimension, metric_type="COSINE")
            yield StorageHandles(
                generation,
                graph_store,
                vector_store,
                values,
                _embedding_stats=stats,
                _embedding_cache=cache,
                _embedding_model=model,
                _embedding_dimension=dimension,
            )
            vector_store.collection.load()
        finally:
            release_milvus(vector_store)
    finally:
        graph_store.close()
    if values.get("_build_id"):
        # Verify the unpublished snapshot before updating the project pointer.
        _read_graph(values)
        read_vectors(values)


@contextmanager
def incremental_storage(values, embedding_stats=None):
    from .embedding_cache import open_embedding_cache
    from .stage_contract import StorageHandles

    stats = embedding_stats if embedding_stats is not None else EmbeddingStats()
    model = values.get("embedding_model") or "model/bge-m3"
    cache = open_embedding_cache(values, model=model)
    dimension = cache.dimension if cache is not None and cache.enabled else None
    graph_store = graph(values)
    try:
        ensure_build_indexes(graph_store)
        vector_store = milvus(values)
        try:
            vector_store.get_collection(collection_name(values))
            yield StorageHandles(
                project_context.from_values(values).generation,
                graph_store,
                vector_store,
                values,
                _embedding_stats=stats,
                _embedding_cache=cache,
                _embedding_model=model,
                _embedding_dimension=dimension,
            )
            vector_store.collection.load()
        finally:
            release_milvus(vector_store)
    finally:
        graph_store.close()


def _model_record_ref(record: Record) -> str | None:
    from .markdown import doc_ref

    data = record.data
    if record.kind in {"table", "field", "relationship"}:
        return reference(record.kind, data)
    if record.kind in _ONTOLOGY_KINDS:
        return bounded_ref(data["ref"])
    if record.kind == "document":
        return doc_ref(data["category"], data["path"])
    return None


def _model_record_references(record: Record):
    from .concept_stage import grain_field_refs

    data = record.data
    if record.kind == "concept":
        for item in data.get("maps_to", ()):
            yield item["ref"], ("table:", "field:")
        for ref in data.get("references", ()):
            yield ref, ("document:",)
    elif record.kind == "metric_definition":
        if "concept_ref" in data:
            yield data["concept_ref"], ("concept:",)
        dependencies = data.get("dependencies", {})
        for ref in dependencies.get("table_refs", data.get("table_refs", ())):
            yield ref, ("table:",)
        for refs in dependencies.get("field_refs", {}).values():
            for ref in refs:
                yield ref, ("field:",)
        for ref in dependencies.get("relationship_refs", ()):
            yield ref, ("relationship:",)
        if isinstance(grain := data.get("grain"), dict):
            for ref in grain_field_refs(grain):
                yield ref, ("field:",)
    if "replaced_by" in data:
        yield (
            data["replaced_by"],
            ("concept:",) if record.kind == "concept" else ("metric:",),
        )
    for evidence in data.get("evidence", ()):
        yield evidence["doc_ref"], ("document:",)


def _validate_model_references(records: list[Record]) -> None:
    """Resolve model references against the whole source snapshot."""
    from .canonical import MODEL_ROOT
    from .markdown import section_instances

    def in_model(record: Record) -> bool:
        return (record.source_file or "").startswith(f"{MODEL_ROOT}/")

    model_records = [record for record in records if in_model(record)]
    if not model_records:
        return
    by_ref: dict[str, Record] = {}
    for record in records:
        ref = _model_record_ref(record)
        if ref is None:
            continue
        previous = by_ref.setdefault(ref, record)
        if previous is not record and (in_model(previous) or in_model(record)):
            raise ValueError(
                f"Duplicate model ID {ref!r}: {previous.source_file} vs {record.source_file}"
            )
    sections_by_doc: dict[str, set[str]] = {}
    for record in model_records:
        for ref, allowed in _model_record_references(record):
            if not ref.startswith(allowed) or bounded_ref(ref) not in by_ref:
                raise ValueError(
                    f"{record.source_file}: Dangling model reference {ref!r}"
                )
        for evidence in record.data.get("evidence", ()):
            if "section_ref" not in evidence:
                continue
            doc_ref = bounded_ref(evidence["doc_ref"])
            doc = by_ref[doc_ref]
            if doc_ref not in sections_by_doc:
                sections_by_doc[doc_ref] = {
                    section.ref
                    for section in section_instances(doc_ref, doc.data["content"])
                }
            if evidence["section_ref"] not in sections_by_doc[doc_ref]:
                raise ValueError(
                    f"{record.source_file}: Dangling model reference "
                    f"{evidence['section_ref']!r} in {doc.source_file}"
                )


def read_sources(values, plugins):
    directory = project_context.from_values(values).source_directory
    from .source_directory import consistent_read

    with consistent_read(directory):
        records, hashes, adapter_stats = [], {}, {}
        from .canonical import exclude_directories
        from .plugins import check_model_source_path
        from .project_types import supports_project_type
        from .source_directory import relative, safe

        project_type = values.get("_project_type") or project_context.project_type(
            values.get("_project_id")
        )
        base_resolved = directory.resolve()
        owned_dirs: list = []
        for cat, plugin, enabled, parameters in plugins:
            if cat != "source" or not enabled:
                continue
            if not supports_project_type(plugin, project_type):
                continue
            owned = getattr(plugin, "owned_paths", None)
            if callable(owned):
                for raw_path in owned(parameters):
                    try:
                        claimed = relative(raw_path)
                        candidate = (directory / claimed).resolve()
                    except ValueError:
                        continue
                    check_model_source_path(claimed, plugin.id)
                    if candidate != base_resolved and candidate.is_relative_to(
                        base_resolved
                    ):
                        check_model_source_path(
                            candidate.relative_to(base_resolved), plugin.id
                        )
                        if plugin.id != "canonical":
                            owned_dirs.append(candidate)

        for category, plugin, enabled, parameters in plugins:
            if category != "source" or not enabled:
                continue
            if not supports_project_type(plugin, project_type):
                continue
            if getattr(plugin, "id", None) == "canonical" and owned_dirs:
                with exclude_directories(tuple(owned_dirs)):
                    result = plugin.read(directory, parameters)
            else:
                result = plugin.read(directory, parameters)
            adapter_stats.update(
                {f"{plugin.id}_{key}": value for key, value in result.stats.items()}
            )

            for path, digest in result.hashes.items():
                check_model_source_path(relative(path), plugin.id)
                if safe(directory, relative(path)).is_file() is False and not any(
                    record.source_key == path for record in result.records
                ):
                    raise ValueError("Source hash does not identify a file")
                if (
                    relative(path).as_posix() != path
                    or not isinstance(digest, str)
                    or not digest
                ):
                    raise ValueError("Invalid source file hash")
                if path in hashes and hashes[path] != digest:
                    raise ValueError("Source adapters disagree on a file hash")
                hashes[path] = digest
            for record in result.records:
                if (
                    not record.source_file
                    or record.source_file not in result.hashes
                    or any(path not in result.hashes for path in record.source_files)
                    or (record.source_key or record.source_file) not in result.hashes
                ):
                    raise ValueError(
                        f"Source adapter {plugin.id} did not report record provenance"
                    )
            records.extend(result.records)
        _validate_model_references(records)
        commit = None
        if (directory / ".git").is_dir():
            from .source_directory import git

            try:
                head = git(directory, "rev-parse", "--verify", "HEAD").decode().strip()
            except ValueError:
                head = None
            if head is not None and not git(
                directory, "status", "--porcelain", "--untracked-files=all"
            ):
                commit = head
        return records, hashes, commit, adapter_stats


def dimension_sources(records):
    result = {}
    for record in records:
        if record.kind == "dimension_value":
            table = list(_dim_table_key(record.data))
            for path in dict.fromkeys((record.source_file, *record.source_files)):
                if path is None:
                    continue
                tables = result.setdefault(path, [])
                if table not in tables:
                    tables.append(table)
    return result


def _load_logs(value):
    try:
        logs = json.loads(value or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    return logs if isinstance(logs, list) else []


def _record_log(build_id, logs, stage, message, level="info"):
    logs.append(
        {
            "timestamp": datetime.now(UTC).isoformat(),
            "stage": stage,
            "level": level,
            "message": message,
        }
    )
    with sessions().begin() as db:
        row = db.get(Build, build_id)
        if row is not None:
            row.logs = json.dumps(logs, ensure_ascii=False)


def _stage_name(stage):
    module = stage.__module__.rsplit(".", 1)[-1]
    return module.removesuffix("_stage")


def _precompute_texts_for_selected(
    selected, all_records, *, touched_lineage: bool = False
) -> list[str]:
    from . import concept_stage, document_stage, table_stage, task_stage

    texts: list[str] = []
    texts.extend(table_stage.vector_texts(selected))
    texts.extend(document_stage.vector_texts(selected))
    # The ontology stage writes all concepts even when selected is incremental.
    texts.extend(concept_stage.vector_texts(all_records))
    if touched_lineage or any(record.kind == "lineage" for record in selected):
        task_records = [r for r in all_records if r.kind == "task"]
    else:
        task_records = selected
    texts.extend(task_stage.vector_texts(task_records))
    return texts


def _should_run_stage(stage, selected, storage) -> bool:
    if not storage.is_incremental:
        return True
    module = stage.__module__
    if module.endswith("table_stage"):
        return any(r.kind in {"table", "field"} for r in selected)
    if module.endswith("dimension_stage"):
        return bool(getattr(storage, "_dirty_tables", None)) or any(
            r.kind == "field" for r in selected
        )
    if module.endswith("document_stage"):
        return any(r.kind == "document" for r in selected)
    if module.endswith("task_stage"):
        return (
            bool(getattr(storage, "rebuilt_table_keys", None))
            or bool(getattr(storage, "_deleted_table_or_field", False))
            or bool(getattr(storage, "_touched_lineage", False))
            or any(
                r.kind in {"task", "lineage", "column_lineage", "table", "field"}
                for r in selected
            )
        )
    return True


def _reconcile_snapshot(storage, records, generation):
    from .relationships import reconcile

    reconcile(storage, records, generation)
    rows = []
    for record in records:
        if record.kind != "relationship":
            continue
        data = record.data
        if "cardinality" in data or "cardinality_source" in data:
            rows.append(
                {
                    "ref": reference("relationship", data),
                    "database": data["from_database"],
                    "table": data["from_table"],
                    "catalog": data.get("from_catalog") or "",
                    "cardinality": data.get("cardinality"),
                    "cardinality_source": data.get("cardinality_source"),
                }
            )
    if rows:
        storage.execute(
            """UNWIND $rows AS row
            MATCH (a:SDATable {generation:$generation, database:row.database, name:row.table})
            WHERE coalesce(a.catalog, '') = row.catalog
            MATCH (a)-[r:RELATES_TO {ref:row.ref}]->(:SDATable {generation:$generation})
            SET r.cardinality = row.cardinality, r.cardinality_source = row.cardinality_source""",
            {"generation": generation, "rows": rows},
        )


def _run_stages_and_reconcile(
    build_id,
    generation,
    storage,
    selected,
    all_records,
    counts,
    failures,
    logs,
    stages_list,
    reconcile_fn,
):
    document_only = not storage.is_incremental and not any(
        record.kind == "table" for record in all_records
    )
    if document_only:
        _record_log(build_id, logs, "build", "纯文档模式（无 DTB 数据）")
    for stage in stages_list:
        if document_only and stage.__module__.endswith("task_stage"):
            counts.update({"task": 0, "lineage": 0, "column_lineage": 0})
            continue
        if not _should_run_stage(stage, selected, storage):
            continue
        stage_started = time.monotonic()
        embedding_before = storage.embedding_counts()
        result = stage(selected, generation, storage)
        elapsed = time.monotonic() - stage_started
        embedding_after = storage.embedding_counts()
        stage_counts = dict(result.counts)
        for key in (
            "embedding_inputs",
            "embedding_unique",
            "embedding_cache_hits",
            "embedding_cache_misses",
        ):
            delta = embedding_after[key] - embedding_before[key]
            stage_counts[key] = delta
            counts[key] += delta
        counts.update(result.counts)
        failures.extend(result.failures)
        for warning in result.warnings:
            _record_log(build_id, logs, _stage_name(stage), warning)
        summary = ", ".join(
            f"{key}={value}" for key, value in sorted(stage_counts.items())
        )
        if result.errors:
            _record_log(
                build_id,
                logs,
                _stage_name(stage),
                f"Failed after {elapsed:.3f}s: " + "; ".join(result.errors),
                "error",
            )
        else:
            _record_log(
                build_id,
                logs,
                _stage_name(stage),
                f"Completed in {elapsed:.3f}s" + (f": {summary}" if summary else ""),
            )
        if result.errors:
            raise ValueError("; ".join(result.errors))
    reconcile_fn(storage, all_records, generation)
    _record_log(build_id, logs, "relationships", "Reconciled relationships")


def _register_build_extraction(db, build, changes):
    from . import upload_extraction

    excluded_refs = set(
        json.loads(build.generated_origin_manifest or "{}").get(
            "excluded_document_refs", ()
        )
    )
    upload_extraction.register_manifest_changes(
        db,
        project_id=build.project_id,
        build_id=build.id,
        changes={
            kind: [
                event
                for event in changes[kind]
                if event["doc_ref"] not in excluded_refs
            ]
            for kind in ("added", "modified")
        },
    )


def _live_manifest(build):
    if build is None or build.source_manifest is None:
        return None
    try:
        manifest = json.loads(build.source_manifest)
    except (TypeError, ValueError):
        return None
    if not isinstance(manifest, dict) or any(
        not isinstance(entry, dict)
        or not all(
            isinstance(entry.get(key), str) and entry[key]
            for key in ("doc_ref", "sha256")
        )
        for entry in manifest.values()
    ):
        return None
    return manifest


def _manifest_can_settle_deletions(build):
    if build is None:
        return False
    # The roots flag describes this snapshot. The older skip reason was
    # relative to the previous build, so an ambiguous legacy snapshot is
    # conservatively excluded from deletion settlement.
    try:
        metadata = json.loads(build.document_changes or "{}")
    except (TypeError, ValueError):
        return False
    if not isinstance(metadata, dict):
        return False
    return (
        metadata.get(
            "markdown_roots_present",
            metadata.get("deletion_skip_reason") != "untrusted_reader_or_config",
        )
        is True
    )


def _live_document_changes(previous, build, old_manifest, new_manifest):
    return classify_document_changes(
        old_manifest,
        new_manifest,
        manifest_unknown=old_manifest is None or new_manifest is None,
        deletions_trusted=_manifest_can_settle_deletions(previous)
        and _manifest_can_settle_deletions(build)
        and (not previous.config_hash or previous.config_hash == build.config_hash),
    )


def go_live(db, project_id, build, *, switched_at=None, actor_id=None):
    """Settle a serving transition in the caller's SQLite writer transaction."""
    from . import corrections, upload_extraction

    generation = build.generation
    pointer = generation_pointer(db, project_id)
    previous_generation = pointer.generation if pointer else None
    if previous_generation == generation and build.go_live_settled:
        return
    previous_row = db.get(KnowledgeGeneration, previous_generation) if pointer else None
    previous = (
        project_context.successful_generation_build(db, previous_row)
        if previous_row is not None
        else None
    )
    old_manifest, new_manifest = _live_manifest(previous), _live_manifest(build)
    changes = _live_document_changes(previous, build, old_manifest, new_manifest)
    if pointer is None:
        db.add(GenerationPointer(project_id=project_id, generation=generation))
    else:
        pointer.generation = generation
    actor = actor_id or upload_extraction.resolve_event_requester(
        db, project_id, build.triggered_by
    )
    deleted = changes["deleted"]
    renamed = changes["renamed"]
    if deleted or renamed:
        values = project_context.normalize_values(
            project_context._read_settings(db, project_id)
        )
        owners = evidence_owners(
            values, generation, project_id, [d["doc_ref"] for d in deleted]
        )
        old_owners = evidence_owners(
            values, previous_generation, project_id, [r["old_doc_ref"] for r in renamed]
        )
        corrections.record_source_deletions(
            project_id=project_id,
            build_id=build.id,
            actor_id=actor,
            deleted=[{**d, "owners": owners.get(d["doc_ref"], [])} for d in deleted]
            + [
                {
                    "source_file": r["old_source_file"],
                    "doc_ref": r["old_doc_ref"],
                    "owners": old_owners.get(r["old_doc_ref"], []),
                }
                for r in renamed
            ],
            db=db,
        )

    if new_manifest is not None:
        old_refs = {
            (path, entry["doc_ref"]) for path, entry in (old_manifest or {}).items()
        }
        new_refs = {(path, entry["doc_ref"]) for path, entry in new_manifest.items()}
        restored = new_refs - old_refs
        if restored:
            corrections.reconcile_source_restoration(db, project_id, restored, new_refs)
    if not build.go_live_settled:
        published = build.pending_auto_reviews or {}
        corrections.publish_auto_reviews(
            db, build, generation, switched_at or datetime.now(UTC), published
        )
        corrections.release_published_revision_locks(db, build, published, actor)
        build.pending_auto_reviews = None
        build.go_live_settled = True
    if deleted or renamed:
        upload_extraction.register_manifest_changes(
            db,
            project_id=project_id,
            build_id=build.id,
            changes=changes,
            requester_id=actor,
            live_event_key=f"go_live:{build.id}:{uuid.uuid4().hex}",
        )


def run_build(build_id, *, verify_projection=None):
    status, counts, error = "failed", {}, None
    failures = []
    stale_overrides = []
    adjudications = []
    new_values = None
    published = False
    stats = EmbeddingStats()
    logs = []
    try:
        with sessions().begin() as db:
            build = db.get(Build, build_id)
            if build is None:
                raise ValueError("Build record not found")
            if build.status == "succeeded":
                published = True
                return
            logs = _load_logs(build.logs)
            build_type = build.build_type or "full"
        _record_log(build_id, logs, "build", f"{build_type} build started")
        with sessions()() as db:
            row = db.get(Build, build_id)
            project_id = (row.project_id if row is not None else None) or "default"
            project_row = db.get(Project, project_id)
            if project_row is None:
                raise ValueError(f"Project {project_id} not found")
            if project_row.status in project_context.FROZEN_STATUSES:
                raise ValueError(project_context.ARCHIVED_DETAIL)
            project_type = project_row.type
        values = (
            settings()
            if project_id == project_context.DEFAULT_PROJECT_ID
            else settings(project_id)
        )
        values["_project_type"] = project_type
        project = project_context.from_values(values, project_id)
        generation = project.generation
        with sessions()() as db:
            existing = db.get(KnowledgeGeneration, generation)
            if existing is not None:
                access_error = project_context.generation_access_error(
                    existing, project.project_id
                )
                if access_error is not None:
                    raise ValueError(access_error)
        if build_type == "full":
            generation = project.new_generation()
            values = project_context.with_generation(values, generation)
            project = project_context.from_values(values)
            new_values = values.copy()
        plugins = configured(
            project.project_id,
            project_type=project_type,
        )
        filters = get_filters()
        config = {
            project_context.SOURCE_DIRECTORY_KEY: str(project.source_directory),
            "neo4j_uri": values["neo4j_uri"],
            "neo4j_user": values["neo4j_user"],
            "milvus_uri": values["milvus_uri"],
            "plugins": [
                (category, plugin.id, plugin.version, parameters)
                for category, plugin, enabled, parameters in plugins
                if enabled and category in {"source", "parser"}
            ],
            "filters": filters,
            project_context.DIMENSION_VALUE_LIMIT_KEY: project.dimension_value_limit,
            "embedding_model": values["embedding_model"],
            "embedding_url": values["embedding_url"],
        }
        config_hash = hashlib.sha256(
            json.dumps(config, sort_keys=True).encode()
        ).hexdigest()
        with sessions().begin() as db:
            build = db.get(Build, build_id)
            # An incremental build still has only an input generation here.
            if build_type == "full":
                build.generation = generation
            build.config_hash = config_hash
        records, hashes, commit, adapter_stats = read_sources(values, plugins)
        current_manifest = document_manifest(
            records,
            hashes,
            {r.source_key for r in records if r.source_key and r.data.get("generated")},
        )
        with sessions()() as db:
            previous_row = (
                db.query(Build)
                .filter(
                    Build.id < build_id,
                    Build.project_id == project.project_id,
                    Build.status == "succeeded",
                    Build.source_hashes.is_not(None),
                )
                .order_by(Build.id.desc())
                .first()
            )
            previous_publication = (
                {
                    "source_manifest": previous_row.source_manifest,
                    "source_hashes": previous_row.source_hashes,
                    "generated_files": previous_row.generated_files,
                    "config_hash": previous_row.config_hash,
                }
                if previous_row is not None
                else None
            )
        markdown_roots = [
            str((parameters or {}).get("path", "knowledge")).strip("/")
            for category, plugin, enabled, parameters in plugins
            if category == "source"
            and enabled
            and getattr(plugin, "id", None) == "markdown"
        ]
        previous_manifest = _previous_document_manifest(
            previous_publication, markdown_roots
        )
        manifest_unknown = previous_manifest is _UNKNOWN_MANIFEST
        roots_present = markdown_roots_present(project.source_directory, plugins)
        deletions_trusted = (
            previous_publication is not None
            and not manifest_unknown
            and roots_present
            and (
                not previous_publication.get("config_hash")
                or previous_publication["config_hash"] == config_hash
            )
        )
        manifest_changes = classify_document_changes(
            None if manifest_unknown else previous_manifest,
            current_manifest,
            baseline=previous_publication is None,
            deletions_trusted=deletions_trusted,
            manifest_unknown=manifest_unknown,
        )
        with sessions()() as db:
            earlier_changes = [
                row[0]
                for row in db.query(Build.document_changes)
                .filter(
                    Build.id < build_id,
                    Build.project_id == project.project_id,
                    Build.status == "succeeded",
                    Build.document_changes.is_not(None),
                )
                .all()
            ]
        rename_aliases: dict[str, str] = {}
        current_doc_refs = {entry["doc_ref"] for entry in current_manifest.values()}
        for raw_changes in earlier_changes:
            try:
                earlier = json.loads(raw_changes)
            except (TypeError, ValueError):
                continue
            for event in (
                earlier.get("renamed", ()) if isinstance(earlier, dict) else ()
            ):
                old_ref = event.get("old_doc_ref")
                new_ref = event.get("doc_ref")
                if (
                    isinstance(old_ref, str)
                    and isinstance(new_ref, str)
                    and old_ref not in current_doc_refs
                ):
                    rename_aliases[old_ref] = new_ref
        rename_aliases.update(
            {
                event["old_doc_ref"]: event["doc_ref"]
                for event in manifest_changes["renamed"]
            }
        )
        _record_log(
            build_id,
            logs,
            "manifest",
            "Documents: "
            f"{len(manifest_changes['added'])} added, "
            f"{len(manifest_changes['modified'])} modified, "
            f"{len(manifest_changes['renamed'])} renamed, "
            f"{len(manifest_changes['deleted'])} deleted"
            + (
                f" (deletions skipped: {manifest_changes['deletion_skip_reason']})"
                if manifest_changes["deletion_skip_reason"]
                else ""
            ),
        )
        source_count = len(records)
        records, filtered_targets = filter_source_records(records, filters)
        filtered = source_count - len(records)
        from . import table_stage
        from .semantic_overrides import apply_overrides_detailed

        if table_stage.apply_overrides.__module__ == table_stage.__name__:
            override_result = apply_overrides_detailed(
                records,
                project.project_id,
                source_dir=project.source_directory,
                build_id=build_id,
                document_aliases=rename_aliases,
            )
            records = override_result.records
            stale_overrides = list(override_result.stale_overrides)
            adjudications = [
                item.model_dump(mode="json") for item in override_result.adjudications
            ]
        else:
            records = table_stage.apply_overrides(records, project.project_id)
            records = rewrite_document_refs(records, rename_aliases)
        records, filtered_ontology_count = filter_ontology(records, filtered_targets)
        filtered += filtered_ontology_count
        if stale_overrides:
            _record_log(
                build_id,
                logs,
                "overrides",
                f"Skipped {len(stale_overrides)} stale override(s): "
                + ", ".join(item["key"] for item in stale_overrides),
                level="info",
            )
        validate_records(records)
        records, ambiguous_dimensions = _resolve_legacy_dimensions(records)
        for database, table in sorted(ambiguous_dimensions):
            _record_log(
                build_id,
                logs,
                "dimension",
                f"WARNING: Ambiguous catalog for dimension values: {database}.{table}; values are not linked",
            )
        origin_manifest = generated_origin_manifest(records, build_id)
        current_entity_hashes = compute_entity_hashes(records)
        _record_log(
            build_id,
            logs,
            "source",
            f"Read {len(records)} records from {len(hashes)} source files",
        )
        dimensions = dimension_sources(records)
        generated = {
            r.source_key for r in records if r.source_key and r.data.get("generated")
        }
        fallback_reason: str | None = None
        previous_entity_hashes: dict[str, str] | None = None
        with sessions().begin() as db:
            build = db.get(Build, build_id)
            build.source_commit = commit
            build.source_hashes = json.dumps(hashes, sort_keys=True)
            build.document_changes = json.dumps(
                {
                    **manifest_changes,
                    "adjudications": adjudications,
                    "markdown_roots_present": roots_present,
                },
                sort_keys=True,
                ensure_ascii=False,
            )
            build.entity_hashes = json.dumps(current_entity_hashes, sort_keys=True)
            build.dimension_tables = json.dumps(dimensions, sort_keys=True)
            build.generated_files = json.dumps(sorted(generated))
            build.config_hash = config_hash
            build_type = build.build_type or "full"
            previous = (
                db.query(Build)
                .filter(
                    Build.id < build_id,
                    Build.project_id == project.project_id,
                    Build.generation == generation,
                    Build.status == "succeeded",
                    Build.source_hashes.is_not(None),
                )
                .order_by(Build.id.desc())
                .first()
            )
            failed_builds = (
                db.query(Build)
                .filter(
                    Build.project_id == project.project_id,
                    Build.generation == generation,
                    Build.id > (previous.id if previous else 0),
                    Build.id < build_id,
                    Build.status == "failed",
                )
                .all()
            )
            if build_type == "incremental":
                if previous is None or not project_context.generation_is_readable(
                    project.project_id, generation
                ):
                    fallback_reason = "no_previous_full"
                elif previous.config_hash != config_hash:
                    fallback_reason = "config_changed"
                elif any(
                    (row.build_type != "incremental" and row.affected_files)
                    or (
                        row.affected_files
                        and row.config_hash
                        and row.config_hash != config_hash
                    )
                    for row in failed_builds
                ):
                    fallback_reason = "previous_full_failed"
                elif previous.entity_hashes is not None:
                    previous_entity_hashes = json.loads(previous.entity_hashes)
                    prev_table_keys = {
                        k for k in previous_entity_hashes if k.startswith("table:")
                    }
                    curr_table_keys = {
                        k for k in current_entity_hashes if k.startswith("table:")
                    }
                    total_tables = max(len(prev_table_keys), len(curr_table_keys))
                    table_diff = hash_difference(
                        {k: previous_entity_hashes[k] for k in prev_table_keys},
                        {k: current_entity_hashes[k] for k in curr_table_keys},
                    )
                    changed_tables = (
                        len(table_diff["added"])
                        + len(table_diff["changed"])
                        + len(table_diff["deleted"])
                    )
                    threshold = _incremental_fallback_threshold(values)
                    if (
                        total_tables >= 5
                        and (changed_tables / total_tables) > threshold
                    ):
                        fallback_reason = "threshold_exceeded"

                if fallback_reason is not None:
                    build_type = "full"
                    generation = project.new_generation()
                    values = project_context.with_generation(values, generation)
                    project = project_context.from_values(values)
                    new_values = values.copy()
                    build.build_type = "full"
                    build.fallback_reason = fallback_reason
                    build.generation = generation
                    previous = None
                    previous_entity_hashes = None
                    failed_builds = []

            previous_hashes = json.loads(previous.source_hashes) if previous else {}
            previous_generated = (
                set(json.loads(previous.generated_files or "[]")) if previous else set()
            )
            prior_dimensions = (
                json.loads(previous.dimension_tables or "{}") if previous else {}
            )
            dirty = set()
            dirty_entities = set()
            old_ids = set()
            dirty_tables = set()
            for failed in failed_builds:
                if failed.affected_files:
                    saved = json.loads(failed.affected_files)
                    dirty.update(saved.get("files", []))
                    dirty_entities.update(saved.get("entities", []))
                    old_ids.update(saved.get("vector_ids", []))
                    dirty_tables.update(
                        _normalize_dim_table(table)
                        for table in saved.get("dimension_tables", [])
                    )
        if fallback_reason is not None:
            _record_log(
                build_id,
                logs,
                "build",
                f"Falling back to full build: {fallback_reason}",
                level="info",
            )

        def _base_counts():
            # Only selected ontology records add their kinds to the build counts.
            base = dict.fromkeys(
                (kind for kind in KINDS.values() if kind not in _ONTOLOGY_KINDS), 0
            )
            base.update(
                {
                    "embedding_inputs": 0,
                    "embedding_unique": 0,
                    "embedding_cache_hits": 0,
                    "embedding_cache_misses": 0,
                }
            )
            base.update(adapter_stats)
            physical_changes = source_file_difference(
                previous_hashes, hashes, previous_generated, generated
            )
            base.update({name: len(paths) for name, paths in physical_changes.items()})
            base["filtered"] = filtered
            return base, physical_changes

        counts, physical_changes = _base_counts()
        _record_log(
            build_id,
            logs,
            "plan",
            "Files: "
            + ", ".join(
                f"{name}={len(paths)}"
                for name, paths in sorted(physical_changes.items())
            )
            + f"; filtered={filtered}",
        )

        use_entity_diff = (
            build_type == "incremental" and previous_entity_hashes is not None
        )
        touched_entities: set[str] = set()
        touched = set()
        if build_type == "full":
            selected = records
        elif use_entity_diff:
            entity_changes = hash_difference(
                previous_entity_hashes, current_entity_hashes
            )
            touched_entities = set().union(*entity_changes.values()) | dirty_entities
            dirty_tables.update(_dim_tables_from_entities(touched_entities))
            selected = select_incremental_records(
                records, touched_entities, dirty_tables
            )
        else:
            changes = hash_difference(previous_hashes, hashes)
            touched = set().union(*changes.values()) | dirty
            selected = incremental_plan(
                records, {"added": touched, "changed": set(), "deleted": set()}
            )
            for path in touched:
                dirty_tables.update(
                    _normalize_dim_table(table)
                    for table in prior_dimensions.get(path, [])
                )
                dirty_tables.update(
                    _normalize_dim_table(table) for table in dimensions.get(path, [])
                )
            if dirty_tables:
                selected = [r for r in selected if r.kind != "dimension_value"] + [
                    r
                    for r in records
                    if r.kind == "dimension_value"
                    and _dim_table_key(r.data) in dirty_tables
                ]
        counts.update(Counter(r.kind for r in selected))

        from .stages import STAGES

        values["_build_id"] = build_id

        def record_affected_files():
            # Inspect the published generation only to preserve affected-files accounting.
            with incremental_storage(values, stats) as storage:
                if use_entity_diff:
                    from .markdown import doc_ref

                    touched_table_refs = sorted(
                        k for k in touched_entities if k.startswith("table:")
                    )
                    touched_table_rows = []
                    for r in selected:
                        if r.kind == "table":
                            touched_table_rows.append(
                                {
                                    "catalog": r.data.get("catalog") or "",
                                    "database": r.data["database"],
                                    "table": r.data["name"],
                                }
                            )
                    touched_task_refs = [
                        bounded_ref("task:" + quote(k[len("task:") :], safe=""))
                        for k in sorted(touched_entities)
                        if k.startswith("task:")
                    ]
                    touched_doc_refs = []
                    for k in sorted(touched_entities):
                        if k.startswith("document:"):
                            cat, path = k[len("document:") :].split("/", 1)
                            touched_doc_refs.append(doc_ref(cat, path))
                    selected_refs = sorted(
                        {
                            *touched_table_refs,
                            *(
                                ref
                                for r in selected
                                if (ref := _entity_ref(r)) is not None
                            ),
                            *touched_task_refs,
                            *touched_doc_refs,
                            *(
                                bounded_ref(k)
                                for k in touched_entities
                                if k.startswith(("concept:", "metric:"))
                            ),
                        }
                    )
                    if touched_table_refs:
                        attached_fields = storage.execute(
                            "MATCH (t:SDATable {generation:$generation})-[:HAS_FIELD]->(f:SDAField {generation:$generation}) "
                            "WHERE t.ref IN $table_refs RETURN f.ref AS ref",
                            {
                                "generation": generation,
                                "table_refs": touched_table_refs,
                            },
                        )
                        selected_refs = sorted(
                            {
                                *selected_refs,
                                *(
                                    row["ref"]
                                    for row in attached_fields
                                    if row.get("ref")
                                ),
                            }
                        )
                    if touched_table_rows:
                        existing_fields = storage.execute(
                            "MATCH (f:SDAField {generation:$generation}) "
                            "WHERE any(t IN $tables WHERE t.database = f.database AND t.table = f.table AND coalesce(t.catalog, '') = coalesce(f.catalog, '')) "
                            "RETURN f.ref AS ref",
                            {
                                "generation": generation,
                                "tables": touched_table_rows,
                            },
                        )
                        selected_refs = sorted(
                            {
                                *selected_refs,
                                *(
                                    row["ref"]
                                    for row in existing_fields
                                    if row.get("ref")
                                ),
                            }
                        )
                    params = {
                        "generation": generation,
                        "files": [],
                        "selected_refs": selected_refs,
                        "touched_tables": touched_table_rows,
                        "tables": [
                            {"catalog": catalog, "database": db, "table": table}
                            for catalog, db, table in sorted(dirty_tables)
                        ],
                    }
                    found = storage.execute(
                        "MATCH (n:SDAEntity {generation:$generation}) "
                        "WHERE n.source_file IN $files OR n.source_key IN $files "
                        "OR any(s IN coalesce(n.source_files, []) WHERE s IN $files) "
                        "OR n.ref IN $selected_refs OR n.doc_id IN $selected_refs "
                        "OR (n:SDAField AND any(t IN $touched_tables WHERE t.database = n.database AND t.table = n.table AND coalesce(t.catalog, '') = coalesce(n.catalog, ''))) "
                        "OR (n:SDADimensionValue AND any(t IN $tables WHERE t.database = n.database AND t.table = n.table AND coalesce(t.catalog, '') = coalesce(n.catalog, ''))) "
                        "RETURN n.ref AS ref",
                        params,
                    )
                    old_ids.update(row["ref"] for row in found if row.get("ref"))
                    old_ids.update(selected_refs)
                    with sessions().begin() as db:
                        db.get(Build, build_id).affected_files = json.dumps(
                            {
                                "files": [],
                                "entities": sorted(touched_entities),
                                "vector_ids": sorted(old_ids),
                                "dimension_tables": sorted(dirty_tables),
                            }
                        )
                else:
                    selected_refs = sorted(
                        {
                            ref
                            for record in selected
                            if (ref := _entity_ref(record)) is not None
                        }
                    )
                    params = {
                        "generation": generation,
                        "files": sorted(touched),
                        "selected_refs": selected_refs,
                        "tables": [
                            {"catalog": catalog, "database": db, "table": table}
                            for catalog, db, table in sorted(dirty_tables)
                        ],
                    }
                    found = storage.execute(
                        "MATCH (n:SDAEntity {generation:$generation}) WHERE n.source_file IN $files OR n.source_key IN $files OR any(s IN coalesce(n.source_files, []) WHERE s IN $files) OR n.ref IN $selected_refs OR n.doc_id IN $selected_refs OR (n:SDADimensionValue AND any(t IN $tables WHERE t.database = n.database AND t.table = n.table AND coalesce(t.catalog, '') = coalesce(n.catalog, ''))) RETURN n.ref AS ref",
                        params,
                    )
                    old_ids.update(row["ref"] for row in found if row["ref"])
                    with sessions().begin() as db:
                        db.get(Build, build_id).affected_files = json.dumps(
                            {
                                "files": sorted(touched),
                                "vector_ids": sorted(old_ids),
                                "dimension_tables": sorted(dirty_tables),
                            }
                        )

        def allocate_snapshot():
            nonlocal generation, values, project, new_values
            generation = project.new_generation()
            values = project_context.with_generation(values, generation)
            project = project_context.from_values(values)
            with sessions().begin() as db:
                db.get(Build, build_id).generation = generation
            new_values = values.copy()

        def write_snapshot(previous_generation=None):
            with build_storage(values, stats) as storage:
                storage.build_id = build_id
                storage.all_records = records
                storage.previous_generation = previous_generation
                storage.is_incremental = False
                _run_stages_and_reconcile(
                    build_id,
                    generation,
                    storage,
                    records,
                    records,
                    counts,
                    failures,
                    logs,
                    STAGES,
                    _reconcile_snapshot,
                )
            return storage

        try:
            previous_generation = None
            if build_type == "incremental":
                previous_generation = generation
                record_affected_files()
                allocate_snapshot()
            written_storage = write_snapshot(previous_generation)
        except Exception as exc:
            if build_type != "incremental":
                raise
            _record_log(
                build_id,
                logs,
                "build",
                f"Incremental build failed ({exc}); falling back to full build",
                "warning",
            )
            # Keep the failed attempt registered until both stores are clean.
            if new_values is not None:
                try:
                    delete_generation_data(new_values)
                except Exception as cleanup_error:  # noqa: BLE001 - preserve the original failure
                    raise RuntimeError(
                        f"{exc}; cleanup failed: {cleanup_error}"
                    ) from exc
                new_values = None
            build_type = "full"
            previous_hashes = {}
            previous_generated = set()
            counts, _ = _base_counts()
            counts.update(Counter(r.kind for r in records))
            failures = []
            with sessions().begin() as db:
                row = db.get(Build, build_id)
                row.build_type = "full"
                row.fallback_reason = "incremental_failed"
                row.affected_files = None
            allocate_snapshot()
            written_storage = write_snapshot()
        if verify_projection is not None:
            verify_projection(values, generation)
        _record_log(build_id, logs, "build", "Build succeeded")
        if new_values is not None:
            from .corrections import (
                auto_review_revisions,
                record_candidate_revision_locks,
            )
            from .migration_category_state import category_states, managed_categories

            with sessions().begin() as db:
                db.execute(text("BEGIN IMMEDIATE"))
                exclusive = bool(
                    managed_categories(category_states(db, project.project_id))
                )
                switched_at = datetime.now(UTC)
                db.add(
                    KnowledgeGeneration(
                        name=generation,
                        project_id=project.project_id,
                        build_id=build_id,
                        created_at=switched_at.isoformat(),
                        d1_marked=written_storage.d1_marked(),
                    )
                )
                build = db.get(Build, build_id)
                build.source_manifest = json.dumps(
                    current_manifest, sort_keys=True, ensure_ascii=False
                )
                build.go_live_settled = False
                build.generated_origin_manifest = json.dumps(
                    origin_manifest, sort_keys=True, ensure_ascii=False
                )
                build.status = "succeeded"
                final_counts = {**counts, **stats.counts()}
                if stale_overrides:
                    final_counts["stale_overrides"] = len(stale_overrides)
                build.counts = json.dumps(final_counts)
                build.error = None
                build.parse_failures = json.dumps(failures, ensure_ascii=False)
                build.stale_overrides = json.dumps(stale_overrides, ensure_ascii=False)
                build.finished_at = switched_at.isoformat()
                build.pending_auto_reviews = auto_review_revisions(records)
                if exclusive:
                    record_candidate_revision_locks(db, build)
                else:
                    go_live(db, project.project_id, build, switched_at=switched_at)
                _register_build_extraction(db, build, manifest_changes)
            published = True
            new_values = None
        if published:
            try:
                prune_generations(values)
            except Exception as exc:  # noqa: BLE001 - retain metadata for retry
                _record_log(
                    build_id, logs, "retention", f"Cleanup failed: {exc}", "error"
                )
        status = "succeeded"
    except Exception as exc:  # noqa: BLE001 - record failure of background work
        error = str(exc)
        if published:
            status = "succeeded"
        if new_values is not None:
            try:
                delete_generation_data(new_values)
            except Exception as cleanup_error:  # noqa: BLE001
                error += f"; cleanup failed: {cleanup_error}"
        with suppress(Exception):
            _record_log(build_id, logs, "build", f"Build failed: {error}", "error")
    finally:
        counts.update(stats.counts())
        with sessions().begin() as db:
            build = db.get(Build, build_id)
            if build is not None and not published:
                build.status = status
                if stale_overrides:
                    counts["stale_overrides"] = len(stale_overrides)
                build.counts = json.dumps(counts)
                build.error = error
                build.parse_failures = json.dumps(failures, ensure_ascii=False)
                build.stale_overrides = json.dumps(stale_overrides, ensure_ascii=False)
                build.finished_at = datetime.now(UTC).isoformat()
                if status == "succeeded" and build.build_type == "incremental":
                    generation_row = db.get(KnowledgeGeneration, build.generation)
                    if generation_row is not None:
                        generation_row.build_id = build_id


def discard_unpublished_generation(db, row, actor_id):
    from .corrections import discard_candidate_locks
    from .upload_extraction import discard_candidate_jobs

    build = project_context.successful_generation_build(db, row)
    if build is not None and not build.go_live_settled:
        discard_candidate_locks(db, build, actor_id)
        discard_candidate_jobs(db, build)


def _prune_keep(db, project, pointer, rows):
    from .migration_category_state import (
        all_admitted,
        category_states,
        eligible,
        managed_categories,
    )

    keep = {pointer.generation} if pointer is not None else set()
    for row in rows:
        if len(keep) >= project.generation_retention:
            break
        keep.add(row.name)

    states = category_states(db, project.project_id)
    current = db.get(KnowledgeGeneration, pointer.generation) if pointer else None
    if current is None or not managed_categories(states):
        return keep

    candidate = rollback = None
    pointer_time = current.created_at or ""
    for row in rows:
        created_at = row.created_at or ""
        newer = candidate is None and created_at > pointer_time
        older = rollback is None and created_at < pointer_time
        if not (newer or older) or not eligible(
            db, project.project_id, row.name, exclusive=True
        ):
            continue
        if newer:
            build = project_context.successful_generation_build(db, row)
            if build is not None and not build.go_live_settled:
                candidate = row.name
                keep.add(candidate)
        elif all_admitted(db, project, row.name, states, require_known=True):
            rollback = row.name
            keep.add(rollback)
        if candidate is not None and rollback is not None:
            break
    return keep


def prune_generations(values):
    project = project_context.from_values(values)
    with sessions().begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        pointer = generation_pointer(db, project.project_id)
        rows = (
            db.query(KnowledgeGeneration)
            .filter(
                KnowledgeGeneration.project_id == project.project_id,
                KnowledgeGeneration.build_id.is_distinct_from(0),
            )
            .order_by(KnowledgeGeneration.created_at.desc())
            .all()
        )
        abandoned = {
            row.generation
            for row in db.query(MigrationGenerationState)
            .filter_by(project_id=project.project_id)
            .filter(MigrationGenerationState.abandoned_at.is_not(None))
        }
        keep = _prune_keep(
            db,
            project,
            pointer,
            [row for row in rows if row.name not in abandoned and not row.deleting],
        )
        expired = []
        for row in rows:
            if row.name not in keep:
                if not row.deleting:
                    discard_unpublished_generation(db, row, "system")
                row.deleting = True
                expired.append(row.name)
    for name in expired:
        _delete_claimed_generation(values, project.project_id, name)


def _delete_claimed_generation(values, project_id, name):
    delete_generation_data(project_context.with_generation(values, name))
    with sessions().begin() as db:
        row = db.get(KnowledgeGeneration, name)
        if row is not None and row.project_id == project_id and row.deleting:
            db.delete(row)


def cleanup_interrupted_generations():
    """Retry interrupted unpublished builds and claimed retention deletions."""
    with sessions()() as db:
        claimed = [
            (row.project_id, row.name)
            for row in db.query(KnowledgeGeneration).filter_by(deleting=True)
            if (pointer := generation_pointer(db, row.project_id)) is None
            or pointer.generation != row.name
        ]
        candidates = [
            (row.id, row.generation, row.project_id or "default")
            for row in db.query(Build).filter(
                Build.status == "failed",
                ~Build.error.like("%; unpublished storage cleaned"),
                Build.generation.is_not(None),
            )
            if db.get(KnowledgeGeneration, row.generation) is None
            and not (
                generation_pointer(db, row.project_id or "default")
                and generation_pointer(db, row.project_id or "default").generation
                == row.generation
            )
        ]
    for project_id, name in claimed:
        try:
            _delete_claimed_generation(_project_settings(project_id), project_id, name)
        except Exception:
            logger.exception("Could not clean claimed generation %s", name)
    for build_id, generation, project_id in candidates:
        try:
            values = _project_settings(project_id)
            delete_generation_data(project_context.with_generation(values, generation))
            with sessions().begin() as db:
                row = db.get(Build, build_id)
                if row and row.error:
                    row.error += "; unpublished storage cleaned"
        except Exception:  # retry on next startup
            logger.exception("Could not clean interrupted generation %s", generation)


def delete_generation_data(values):
    evict_vector_reader(values)
    project = project_context.from_values(values)
    store = graph(values)
    try:
        delete_batches(
            lambda query, params: execute(store, query, params),
            "MATCH (n:SDAEntity {generation:$generation})",
            "n",
            {"generation": project.generation},
            detach=True,
        )
    finally:
        store.close()
    client = MilvusClient(uri=values["milvus_uri"])
    try:
        name = collection_name(values)
        if client.has_collection(name):
            client.drop_collection(name)
    finally:
        client.close()


@dataclass(frozen=True)
class CandidateGeneration:
    """Handle to an isolated temporary candidate generation and its working copy."""

    project_id: str
    generation: str
    source_directory: Path
    stats: EmbeddingStats
    embedding_counts: Mapping[str, int] | None = None


def _new_candidate_name(project: project_context.ProjectContext) -> str:
    prefix = project.generation_prefix
    if not prefix or not prefix[0].isalpha():
        prefix = "cand_"
    else:
        prefix = f"{prefix}cand_"
    max_prefix = min(len(prefix), 40)
    return prefix[:max_prefix] + uuid.uuid4().hex[: 64 - max_prefix][:16]


def _prepare_candidate_workspace(
    base_source_dir: Path,
    work_source_dir: Path,
    overlay_files: Mapping[str, str | None] | None,
) -> Path:
    from .source_directory import relative

    if work_source_dir.exists():
        shutil.rmtree(work_source_dir)
    work_source_dir.parent.mkdir(parents=True, exist_ok=True)
    if base_source_dir.exists():
        from .source_directory import consistent_read

        with consistent_read(base_source_dir) as source_dir:
            shutil.copytree(source_dir, work_source_dir, dirs_exist_ok=True)
    else:
        work_source_dir.mkdir(parents=True, exist_ok=True)

    root_resolved = work_source_dir.resolve()
    for rel_path, content in (overlay_files or {}).items():
        clean_rel = relative(rel_path)
        target = (root_resolved / clean_rel).resolve()
        if target != root_resolved and not target.is_relative_to(root_resolved):
            raise ValueError(f"Overlay path escapes candidate directory: {rel_path}")
        if content is None:
            if target.is_file() or target.is_symlink():
                target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    return work_source_dir


def _cleanup_values_for_project(project_id: str) -> dict:
    try:
        return settings(project_id)
    except project_context.ProjectNotFound:
        return settings()


def build_candidate_generation(
    project_id: str = project_context.DEFAULT_PROJECT_ID,
    *,
    overlay_files: Mapping[str, str | None] | None = None,
    candidate_source_dir: str | Path | None = None,
    generation_name: str | None = None,
) -> CandidateGeneration:
    """Build an isolated temporary candidate generation without touching GenerationPointer."""
    from .semantic_overrides import apply_overrides_detailed
    from .stages import STAGES

    values = settings(project_id)
    project = project_context.from_values(values, project_id)
    if project.status in project_context.FROZEN_STATUSES:
        raise ValueError(project_context.ARCHIVED_DETAIL)

    cand_gen = generation_name or _new_candidate_name(project)
    work_dir = project_context.candidate_generations_dir(project.project_id) / cand_gen
    work_source = work_dir / "source"
    stats = EmbeddingStats()

    with sessions().begin() as db:
        db.add(
            KnowledgeGeneration(
                name=cand_gen,
                project_id=project.project_id,
                build_id=None,
                created_at=datetime.now(UTC).isoformat(),
                deleting=False,
            )
        )

    try:
        base_dir = (
            Path(candidate_source_dir).resolve()
            if candidate_source_dir is not None
            else project.source_directory
        )
        _prepare_candidate_workspace(base_dir, work_source, overlay_files)
        cand_values = project_context.with_source_directory(
            project_context.with_generation(values, cand_gen),
            work_source,
        )
        cand_values["_project_id"] = project.project_id
        cand_values["_project_type"] = project.project_type

        plugins = configured(project.project_id, project_type=project.project_type)
        filters = get_filters()
        records, _, _, _ = read_sources(cand_values, plugins)
        records, filtered_targets = filter_source_records(records, filters)
        override_result = apply_overrides_detailed(
            records,
            project.project_id,
            source_dir=work_source,
        )
        records, _ = filter_ontology(override_result.records, filtered_targets)
        validate_records(records)

        with build_storage(cand_values, stats) as storage:
            for stage in STAGES:
                result = stage(records, cand_gen, storage)
                if result.errors:
                    raise ValueError("; ".join(result.errors))
            _reconcile_snapshot(storage, records, cand_gen)
            emb_counts = storage.embedding_counts()

        with sessions().begin() as db:
            row = db.get(KnowledgeGeneration, cand_gen)
            if row is not None:
                row.build_id = 0
        return CandidateGeneration(
            project.project_id, cand_gen, work_source, stats, emb_counts
        )
    except Exception:
        destroy_candidate_generation(cand_gen, project.project_id)
        raise


def destroy_candidate_generation(
    generation: str, project_id: str | None = None
) -> None:
    """Deterministically tear down a candidate generation's storage, workdir, and DB row."""
    resolved_pid = project_id or project_context.DEFAULT_PROJECT_ID
    with sessions().begin() as db:
        row = db.get(KnowledgeGeneration, generation)
        if row is not None:
            resolved_pid = row.project_id
            pointer = generation_pointer(db, resolved_pid)
            if pointer is not None and pointer.generation == generation:
                raise ValueError(f"Refusing to destroy active generation {generation}")
            row.deleting = True
        else:
            pointer = generation_pointer(db, resolved_pid)
            if pointer is not None and pointer.generation == generation:
                raise ValueError(f"Refusing to destroy active generation {generation}")

    values = _cleanup_values_for_project(resolved_pid)
    cand_values = project_context.with_generation(values, generation)
    delete_generation_data(cand_values)

    work_dir = project_context.candidate_generations_dir(resolved_pid) / generation
    shutil.rmtree(work_dir, ignore_errors=True)
    with suppress(OSError):
        work_dir.parent.rmdir()

    with sessions().begin() as db:
        row = db.get(KnowledgeGeneration, generation)
        if row is not None:
            db.delete(row)


@contextmanager
def candidate_generation(
    project_id: str = project_context.DEFAULT_PROJECT_ID,
    *,
    overlay_files: Mapping[str, str | None] | None = None,
    candidate_source_dir: str | Path | None = None,
    generation_name: str | None = None,
):
    """Build a temporary isolated 候选知识代 and guarantee deterministic teardown."""
    cand = build_candidate_generation(
        project_id,
        overlay_files=overlay_files,
        candidate_source_dir=candidate_source_dir,
        generation_name=generation_name,
    )
    try:
        yield cand
    finally:
        destroy_candidate_generation(cand.generation, cand.project_id)


def cleanup_candidate_generations(project_id: str | None = None) -> int:
    """Sweep orphan candidate generations left by crashes or project deletion."""
    cleaned = 0
    handled: set[tuple[str, str]] = set()
    with sessions()() as db:
        query = db.query(KnowledgeGeneration).filter(KnowledgeGeneration.build_id == 0)
        if project_id is not None:
            query = query.filter(KnowledgeGeneration.project_id == project_id)
        rows = [(row.name, row.project_id) for row in query.all()]

    for cand_gen, pid in rows:
        handled.add((pid, cand_gen))
        try:
            destroy_candidate_generation(cand_gen, pid)
            cleaned += 1
        except Exception:  # noqa: BLE001 - retry on next startup if storage is unreachable
            logger.warning(
                "Could not clean orphan candidate generation %s (%s)", cand_gen, pid
            )

    root = project_context.projects_root()
    if root.exists():
        project_dirs = (
            [root / project_id]
            if project_id is not None
            else [p for p in root.iterdir() if p.is_dir() and not p.is_symlink()]
        )
        for pdir in project_dirs:
            cand_root = pdir / ".candidates"
            if not cand_root.is_dir():
                continue
            pid = pdir.name
            for entry in list(cand_root.iterdir()):
                if not entry.is_dir():
                    continue
                if (pid, entry.name) in handled:
                    continue
                try:
                    destroy_candidate_generation(entry.name, pid)
                except Exception:  # noqa: BLE001 - best-effort sweep for filesystem-only orphans
                    logger.warning(
                        "Best-effort storage sweep skipped for orphan %s", entry.name
                    )
                    shutil.rmtree(entry, ignore_errors=True)
                cleaned += 1
            with suppress(OSError):
                cand_root.rmdir()
    return cleaned


def existing_refs(refs, project_id=None):
    """Return the evidence ids present in the current knowledge generation."""
    wanted = sorted({ref for ref in refs if ref})
    if not wanted:
        return set()
    values = _project_settings(project_id)
    project = project_context.from_values(values)
    rows = execute(
        read_graph(values),
        """MATCH (n:SDAEntity {generation:$generation})
        WHERE n.ref IN $refs
        RETURN DISTINCT n.ref AS ref""",
        {"generation": project.generation, "refs": wanted},
    )
    return {row["ref"] for row in rows if row.get("ref")}


def _cypher_document_visible(node):
    return f"(coalesce({node}.generated, false) OR NOT coalesce({node}.category, '') IN $hidden)"


def _cypher_chunk_visible(node):
    return (
        f"{_cypher_document_visible(node)} AND "
        f"($excluded_source IS NULL OR coalesce({node}.source_key, '') <> $excluded_source)"
    )


def _milvus_chunk_visible(hidden, excluded_source):
    filters = []
    if hidden:
        category = 'metadata["category"]'
        # A missing category is equivalent to an empty string. Milvus negation
        # alone does not include missing JSON keys.
        missing = f"not exists {category} or " if "" not in hidden else ""
        filters.append(
            f'(metadata["generated"] == true or {missing}'
            f"{category} not in {json.dumps(hidden, ensure_ascii=False)})"
        )
    if excluded_source:
        filters.append(
            '(not exists metadata["source_key"] or metadata["source_key"] != '
            + json.dumps(excluded_source, ensure_ascii=False)
            + ")"
        )
    return " and ".join(filters)


def _section_pointers(
    project, refs, subject, *, hidden=(), excluded_source=None, direct_refs=()
):
    if not refs and not direct_refs:
        return {}, set()
    rows = execute(
        read_graph(project.values),
        f"""CALL {{
          MATCH (owner:SDAEntity {{generation:$generation}})-[:HAS_EVIDENCE]->(e:SDAEvidence {{generation:$generation}})
          WHERE owner.ref IN $refs AND e.status = 'fresh'
          MATCH (d:SDADocument {{generation:$generation, ref:e.doc_ref}})-[:HAS_SECTION]->(s:SDASection {{generation:$generation, ref:e.section_ref}})
          WHERE {_cypher_chunk_visible("d")}
          RETURN DISTINCT owner.ref AS owner_ref, d.ref AS doc_ref, s.ref AS section_ref,
                          d.category AS category, d.generated AS generated, null AS direct_ref
          UNION ALL
          UNWIND $direct_refs AS ref
          MATCH (d:SDADocument {{generation:$generation}})
          WHERE d.ref = ref OR (ref STARTS WITH 'knowledge:' AND
                (d.knowledge_ref = ref OR ref IN coalesce(d.knowledge_refs, [])))
          WITH ref, collect(d) AS documents
          WHERE all(d IN documents WHERE {_cypher_chunk_visible("d")})
          UNWIND documents AS d
          RETURN null AS owner_ref, d.ref AS doc_ref, null AS section_ref,
                 d.category AS category, d.generated AS generated, ref AS direct_ref
        }}
        RETURN owner_ref, doc_ref, section_ref, category, generated, direct_ref
        ORDER BY owner_ref, doc_ref, section_ref""",
        {
            "generation": project.generation,
            "refs": refs,
            "hidden": list(hidden),
            "excluded_source": excluded_source,
            "direct_refs": direct_refs,
        },
    )
    pointers = {}
    visible_refs = set()
    for row in rows:
        if row["direct_ref"] is not None:
            visible_refs.add(row["direct_ref"])
            continue
        doc_ref, section_ref = row["doc_ref"], row["section_ref"]
        pointer = {"doc_ref": doc_ref, "section_ref": section_ref}
        if subject:
            pointer["evidence_token"] = project_context.evidence_token(
                project, subject, doc_ref, section_ref
            )
        pointers.setdefault(row["owner_ref"], []).append(pointer)
    return pointers, visible_refs


def describe(
    names=None,
    database=None,
    search=None,
    summary=False,
    project_id=None,
    *,
    subject=None,
    generation=...,
    persist_policy=True,
):
    """Describe tables in the selected generation.

    Omit generation to resolve the current read. An explicit None means the
    caller already resolved the read and found no generation.
    """
    from .migration_category_state import NoReadableGeneration, read_policy

    values = _project_settings(project_id)
    project = project_context.from_values(values)
    decision = read_policy(
        project, category=None, generation=generation, persist=persist_policy
    )
    if decision.generation is None:
        raise NoReadableGeneration()
    if project.generation != decision.generation:
        values = project_context.with_generation(values, decision.generation)
    store = read_graph(values)
    if isinstance(store, _EmptyGraph):
        raise NoReadableGeneration()
    # Three-part requests match the stored catalog exactly; a catalog-less
    # knowledge generation cannot answer them, so it returns nothing instead of
    # falling back to a same-named table in another (or unknown) catalog.
    catalog_names = (
        [
            name.lower()
            for name in names
            if isinstance(name, str) and name.count(".") == 2
        ]
        if names
        else None
    )
    filters = """MATCH (t:SDATable {generation:$generation})
            WHERE ($names IS NULL OR t.name IN $names OR t.database + '.' + t.name IN $names
                   OR (t.catalog IS NOT NULL
                       AND toLower(t.catalog + '.' + t.database + '.' + t.name)
                           IN $catalog_names))
              AND ($database IS NULL OR t.database = $database)
              AND ($search IS NULL OR toLower(t.name) CONTAINS toLower($search))"""
    parameters = {
        "generation": decision.generation,
        "names": names,
        "catalog_names": catalog_names,
        "database": database,
        "search": search,
        "hidden": sorted(decision.hidden_categories),
    }
    linked_documents = f"""
            OPTIONAL MATCH (t)-[:HAS_DOCUMENT]->(d:SDADocument {{generation:$generation}})
            WHERE {_cypher_document_visible("d")}"""
    if summary:
        rows = execute(
            store,
            filters
            + """
            OPTIONAL MATCH (t)-[:HAS_FIELD]->(f:SDAField {generation:$generation})
            WITH t, count(f) AS field_count,
                 sum(CASE WHEN f.partition = true THEN 1 ELSE 0 END) AS partition_count
            """
            + linked_documents
            + """
            RETURN properties(t) AS table, field_count,
                   count(d) AS document_count,
                   partition_count > 0 AS has_partition
            ORDER BY coalesce(table.catalog, ''),table.database,table.name""",
            parameters,
        )
        summary_rows = []
        for row in rows:
            item = {
                "name": row["table"]["name"],
                "database": row["table"]["database"],
                "comment": row["table"].get("comment", ""),
                "ref": row["table"]["ref"],
                "field_count": row["field_count"],
                "document_count": row["document_count"],
                "has_partition": bool(row["has_partition"]),
                **{
                    key: row["table"][key]
                    for key in ("class", "origin", "verified_by_human")
                    if key in row["table"]
                },
            }
            if row["table"].get("catalog"):
                item["catalog"] = row["table"]["catalog"]
            summary_rows.append(item)
        return summary_rows
    rows = execute(
        store,
        filters
        + """
            OPTIONAL MATCH (t)-[:HAS_FIELD]->(f:SDAField {generation:$generation})
            WITH t, collect(properties(f)) AS fields
        """
        + linked_documents
        + """
            WITH t, fields, collect(d { .ref, .path, category:coalesce(d.category, ''), generated:coalesce(d.generated, false) }) AS documents
            OPTIONAL MATCH (t)-[r_out:RELATES_TO]->(:SDATable {generation:$generation})
            WITH t, fields, documents, collect(properties(r_out)) AS out_rels
            OPTIONAL MATCH (:SDATable {generation:$generation})-[r_in:RELATES_TO]->(t)
            RETURN properties(t) AS table, fields,
              documents,
              out_rels, collect(properties(r_in)) AS in_rels ORDER BY coalesce(table.catalog, ''),table.database,table.name""",
        parameters,
    )

    def _format_table_row(row):
        docs = [
            {**d, "generated": bool(d.get("generated", False))}
            for d in (row.get("documents") or [])
            if d and d.get("ref")
        ]
        rels_by_ref = {}
        for rel in [*(row.get("out_rels") or []), *(row.get("in_rels") or [])]:
            if not rel or not rel.get("ref"):
                continue
            entry = {
                "name": rel.get("name", ""),
                "ref": rel["ref"],
                **{
                    key: rel[key]
                    for key in ("class", "origin", "verified_by_human")
                    if key in rel
                },
                "from_table": rel.get("from_table", ""),
                "from_columns": list(rel.get("from_columns") or []),
                "to_table": rel.get("to_table", ""),
                "to_columns": list(rel.get("to_columns") or []),
            }
            if rel.get("description"):
                entry["description"] = rel["description"]
            if rel.get("instructions"):
                entry["instructions"] = rel["instructions"]
            rels_by_ref.setdefault(rel["ref"], entry)
        return {
            **row["table"],
            "fields": row["fields"],
            "documents": docs,
            "relationships": [rels_by_ref[k] for k in sorted(rels_by_ref)],
        }

    return [_format_table_row(r) for r in rows]


def dimension_values(database, table, field, project_id=None, catalog=None):
    """Return every indexed value for one field in the current generation."""
    values = _project_settings(project_id)
    project = project_context.from_values(values)
    store = read_graph(values)
    if catalog is None:
        from .mcp_contract import ToolInvalidInput

        candidates = execute(
            store,
            "MATCH (t:SDATable {generation:$generation, database:$database, name:$table}) "
            "RETURN DISTINCT coalesce(t.catalog, '') AS catalog",
            {"generation": project.generation, "database": database, "table": table},
        )
        catalogs = {row["catalog"] for row in candidates}
        if len(catalogs) > 1 and "" not in catalogs:
            names = sorted(f"{c}.{database}.{table}" for c in catalogs)
            raise ToolInvalidInput(
                "422: ambiguous table; candidates: " + ", ".join(names)
            )
        catalog = "" if "" in catalogs or not catalogs else next(iter(catalogs))
    rows = execute(
        store,
        """MATCH (v:SDADimensionValue {generation:$generation})
           WHERE v.database = $database AND v.table = $table AND v.field = $field
             AND NOT coalesce(v.ambiguous_catalog, false)
             AND coalesce(v.catalog, '') = $catalog
           RETURN v.value AS value ORDER BY v.value""",
        {
            "generation": project.generation,
            "database": database,
            "table": table,
            "field": field,
            "catalog": catalog or "",
        },
    )
    return [row["value"] for row in rows if isinstance(row.get("value"), str)]


# Ranking constants are versioned so clients can interpret scores consistently.
RANKING_VERSION = "6"
RRF_K = 60
SOURCE_WEIGHTS = {
    "exact": 2.0,
    "alias": 1.25,
    "fulltext": 1.0,
    "vector": 1.0,
    "graph": 0.5,
}
MAPPING_EXPANSION_LIMIT = 200
SearchScope = Literal["tables", "fields", "docs", "tasks", "concepts", "metrics", "all"]
ALL_SEARCH_SCOPES = tuple(name for name in get_args(SearchScope) if name != "all")
_MODE_ALLOWED_SCOPES = {
    "rag": frozenset({"docs", "tables", "fields", "tasks"}),
    "hybrid": frozenset(ALL_SEARCH_SCOPES),
    "structured": frozenset({"tables", "fields", "tasks", "concepts", "metrics"}),
}


def allowed_scopes(mode: project_context.RetrievalMode) -> frozenset[str]:
    """Scopes a retrieval mode permits for explicit requests and ``all``."""
    try:
        return _MODE_ALLOWED_SCOPES[mode]
    except KeyError:
        raise ValueError(f"Invalid retrieval mode: {mode}") from None


def fuse(sources, limit, weights=None):
    weights = SOURCE_WEIGHTS if weights is None else weights
    merged = {}
    for source, hits in sources.items():
        for rank, item in enumerate(hits, 1):
            entry = merged.setdefault(
                item["ref"], {**item, "score": 0.0, "sources": []}
            )
            entry["score"] += weights[source] / (RRF_K + rank)
            entry["sources"].append(source)
    for entry in merged.values():
        if entry["ref"].startswith("task:") and not entry.get("has_output", False):
            entry["score"] *= 0.5
        entry["type"] = entry["ref"].split(":", 1)[0]
        channels = {
            "lexical" if source in ("alias", "fulltext") else source
            for source in entry["sources"]
        }
        entry["confidence"] = (
            "high"
            if "exact" in channels or len(channels) >= 2
            else "medium"
            if "lexical" in channels
            else "low"
        )
    return sorted(merged.values(), key=lambda x: (-x["score"], x["ref"]))[:limit]


def mark_ambiguity(results, query):
    """Flag possible conflicting definitions when different documents mention a term.

    This is deliberately conservative: it signals a need to inspect the cited
    passages, rather than claiming to understand or resolve their definitions.
    """
    candidates = [
        item
        for item in results
        if item.get("doc_id") and query.casefold() in item.get("content", "").casefold()
    ]
    refs = sorted({item["ref"] for item in candidates})
    ambiguous = len({item["doc_id"] for item in candidates}) > 1
    for item in results:
        item["ambiguous"] = ambiguous and item in candidates
        item["ambiguity_refs"] = refs if item["ambiguous"] else []
    return results


def _expose_knowledge_refs(results):
    """Expose the structured id/rev carried by a document or chunk hit."""
    from .knowledge_refs import entries_from_data

    for hit in results:
        entries = entries_from_data(hit)
        if not entries:
            continue
        hit["knowledge"] = entries
        hit["knowledge_refs"] = [item["ref"] for item in entries]
        if len(entries) == 1:
            hit["knowledge_ref"] = entries[0]["ref"]
            hit["state"] = entries[0].get("state")
    return results


def _attach_evidence_pointers(
    hits, project, subject, *, hidden=(), excluded_source=None
):
    """Attach signed section pointers to the final search hits."""
    check_direct = bool(hidden or excluded_source)
    direct_refs = (
        sorted(
            {
                ref
                for hit in hits
                if hit.get("section_ref") and "evidence" not in hit
                for ref in hit.get("knowledge_refs") or []
            }
        )
        if check_direct
        else []
    )
    pointers, visible_refs = _section_pointers(
        project,
        [hit["ref"] for hit in hits if hit["type"] in {"concept", "metric"}],
        subject,
        hidden=hidden,
        excluded_source=excluded_source,
        direct_refs=direct_refs,
    )
    for hit in hits:
        if hit["ref"] in pointers:
            hit["evidence"] = pointers[hit["ref"]]
    for hit in hits:
        refs = hit.get("knowledge_refs") or []
        section_ref = hit.get("section_ref")
        if not refs or not section_ref or "evidence" in hit:
            continue
        hit["evidence"] = []
        for ref in refs:
            if check_direct and ref not in visible_refs:
                continue
            hit["evidence"].append(
                {
                    "doc_ref": ref,
                    "section_ref": section_ref,
                    "evidence_token": project_context.evidence_token(
                        project, subject, ref, section_ref
                    ),
                }
            )
    return hits


def _scope_for_item(item):
    """Return the search scope a graph item belongs to."""
    ref = item.get("ref", "")
    kind = ref.split(":", 1)[0]
    if kind == "chunk" or (kind == "document" and "#chunk-" in ref):
        return "docs"
    return kind + "s"


def _item_in_scopes(item, scopes):
    return _scope_for_item(item) in scopes


def _merge_concept_matches(matches):
    """Keep one complete mapping per Concept, preferring primary edges."""
    normalized = [
        {
            "name": match.get("name"),
            "concept_ref": match["concept_ref"],
            "description": match.get("description"),
            "condition": match.get("condition"),
            "is_primary": bool(match.get("is_primary", False)),
        }
        for match in matches
        if match.get("concept_ref")
    ]
    normalized.sort(
        key=lambda match: (
            not match["is_primary"],
            match["concept_ref"],
            str(match.get("description") or ""),
            str(match.get("condition") or ""),
        )
    )
    unique = {}
    for match in normalized:
        unique.setdefault(match["concept_ref"], match)
    return list(unique.values())


def _mapping_relevance(item, matches, query):
    """Rank mapped fields by how directly their mapping text explains the query."""
    if not matches:
        # Unmapped neighbours keep the historical seed-then-ref ordering.
        return 1
    term = query.strip().casefold()
    if not term:
        return 1
    parts = [item.get("name"), item.get("comment"), item.get("description")]
    for match in matches:
        # The concept name is shared by every field it maps, so it does not
        # distinguish which mapped field actually explains the query.
        parts.extend((match.get("description"), match.get("condition")))
    text = " ".join(str(part) for part in parts if part).casefold()
    if term in text:
        return 0
    tokens = [token for token in term.split() if len(token) >= 2]
    return 0 if any(token in text for token in tokens) else 1


def escape_lucene(text: str) -> str:
    """Escape Lucene syntax, including upper-case boolean operators."""
    return re.sub(r'[+\-&|!(){}\[\]^"~*?:\\/]|\b(?:AND|OR|NOT)\b', r"\\\g<0>", text)


@dataclass(frozen=True)
class SearchResult:
    """Internal search result carrying hits plus request-level rerank metadata."""

    hits: list[dict]
    project_id: str
    project_type: str
    generation: str
    ranking_version: str
    rerank_enabled: bool
    rerank_status: rerank_client.RerankStatus
    rerank_reason: str
    rerank_model: str | None
    rerank_candidate_count: int
    rerank_elapsed_ms: float
    policy_fingerprint: str
    pre_rerank_candidates: tuple[dict, ...] = ()


def _off_rerank_reason(
    project: project_context.ProjectContext, scope: SearchScope
) -> str:
    if scope != "docs":
        return "scope_not_docs"
    if project.project_type != "warehouse":
        return "non_warehouse"
    trusted = (
        project._trusted_project_type
        if project._trusted_project_type is not None
        else project._values.get("_project_type") in ("warehouse", "document")
    )
    if not trusted:
        return "untrusted_project_type"
    return "disabled"


def _maybe_rerank_docs(
    query: str,
    scope: SearchScope,
    project: project_context.ProjectContext,
    values: Mapping[str, object],
    results: list[dict],
) -> tuple[list[dict], rerank_client.RerankOutcome]:
    if scope != "docs" or not project.rerank_enabled:
        reason = _off_rerank_reason(project, scope)
        fingerprint = rerank_client.compute_policy_fingerprint(
            ranking_version=RANKING_VERSION,
            rerank_enabled=project.rerank_enabled,
            config=None,
        )
        return results, rerank_client.RerankOutcome(
            status="off",
            reason=reason,
            model=None,
            candidate_count=0,
            elapsed_ms=0.0,
            policy_fingerprint=fingerprint,
        )

    try:
        config = rerank_config.rerank_config_from_values(
            values, require_configured=True
        )
    except ValueError:
        try:
            partial_config = rerank_config.rerank_config_from_values(
                values, require_configured=False
            )
        except ValueError:
            partial_config = None
        invalid_config = (
            partial_config
            if partial_config is not None
            and (not partial_config.url or not partial_config.model)
            else None
        )
        return rerank_client.rerank_docs_candidates(
            query,
            results,
            config=invalid_config,
            ranking_version=RANKING_VERSION,
            rerank_enabled=True,
        )

    return rerank_client.rerank_docs_candidates(
        query,
        results,
        config=config,
        ranking_version=RANKING_VERSION,
        rerank_enabled=True,
    )


def search(query, scope: SearchScope, top_k, category=None, project_id=None):
    return _search_with_meta(
        query, scope, top_k, category=category, project_id=project_id
    ).hits


_DEFAULT_SEARCH = search


def _related_table_hits(values, generation, refs, existing_refs, limit):
    from .relationships import is_effective_relationship

    rows = execute(
        read_graph(values),
        """MATCH (seed:SDATable {generation:$generation})-[r:RELATES_TO]-
                  (target:SDATable {generation:$generation})
        WHERE seed.ref IN $refs AND NOT target.ref IN $existing_refs
        RETURN DISTINCT properties(target) AS item, r {.state} AS relationship
        ORDER BY item.ref""",
        {"generation": generation, "refs": refs, "existing_refs": existing_refs},
    )
    related = {}
    for row in rows:
        if is_effective_relationship(row["relationship"]):
            item = row["item"]
            related[item["ref"]] = item
    return fuse({"graph": list(related.values())}, limit)


def _search_with_meta(
    query,
    scope: SearchScope,
    top_k,
    category=None,
    project_id=None,
    *,
    mode: project_context.RetrievalMode | None = None,
    subject: str | None = None,
    skip_rerank: bool = False,
    capture_pre_rerank_limit: int | None = None,
) -> SearchResult:
    from .migration_category_state import read_policy

    if scope not in get_args(SearchScope):
        raise ValueError("Invalid search scope")
    values = _project_settings(project_id)
    project = project_context.from_values(values)
    decision = read_policy(project, category, mode)
    return _search_with_policy(
        query,
        scope,
        top_k,
        category,
        project=project,
        decision=decision,
        subject=subject,
        skip_rerank=skip_rerank,
        capture_pre_rerank_limit=capture_pre_rerank_limit,
    )


def _search_with_policy(
    query,
    scope: SearchScope,
    top_k,
    category=None,
    *,
    project: project_context.ProjectContext,
    decision,
    subject: str | None = None,
    skip_rerank: bool = False,
    capture_pre_rerank_limit: int | None = None,
) -> SearchResult:
    from .migration_category_state import NoReadableGeneration

    if decision.generation is None:
        raise NoReadableGeneration()
    values = project.values
    if project.generation != decision.generation:
        values = project_context.with_generation(values, decision.generation)
        project = project_context.from_values(values)
    effective_mode = decision.mode
    allowed = allowed_scopes(effective_mode)
    if scope != "all" and scope not in allowed:
        raise project_context.RetrievalForbidden(
            f"scope '{scope}' is not available in '{effective_mode}' mode; "
            f"allowed scopes: {', '.join(sorted(allowed))}"
        )
    if category is not None and scope not in ("docs", "all"):
        raise ValueError("category requires docs or all scope")
    hidden = sorted(decision.hidden_categories)
    if effective_mode == "structured":
        category = None
    from .semantic_overrides import OVERRIDE_METRICS_SOURCE_KEY

    # Metric override sources duplicate metrics only while metrics are in the
    # search surface; RAG keeps them visible as ordinary documents.
    excluded_source = None if effective_mode == "rag" else OVERRIDE_METRICS_SOURCE_KEY
    vector = np.array(embed(values, [query])[0], dtype=np.float32)
    generation = project.generation
    candidate_limit = top_k * 3
    graph_limit = max(50, top_k)
    if scope == "all":
        scopes = [name for name in ALL_SEARCH_SCOPES if name in allowed]
    elif scope == "fields":
        scopes = ["fields", "concepts"]
    else:
        scopes = [scope]
    # Fields, documents and Concepts can all seed graph recall of a table.
    search_scopes = (
        ["tables", "fields", "docs", "concepts"] if scope == "tables" else scopes
    )
    # In metrics scope, concept aliases and exact field names can seed graph
    # recall without consuming the metric fulltext or vector candidate budget.
    exact_scopes = (
        ["fields", "concepts", "metrics"] if scope == "metrics" else search_scopes
    )
    alias_term = query.strip().lower()
    mapping_terms = [alias_term] if alias_term else []
    mapping_terms.extend(token for token in alias_term.split() if len(token) >= 2)
    params = {
        "generation": generation,
        "query": query,
        "term": escape_lucene(query),
        "alias_term": alias_term,
        "limit": candidate_limit,
        "scopes": search_scopes,
        "exact_scopes": exact_scopes,
        "category": category,
        "hidden": hidden,
        "excluded_source": excluded_source,
    }

    def lexical():
        # The fulltext index is shared. Apply the project generation filter
        # before limiting the hits returned by Neo4j.
        read_index = knowledge_fulltext.read_index_clause()
        lexical_query = f"""CALL {{
          MATCH (n:SDAEntity {{generation:$generation}})
          WHERE ((n:SDATable AND 'tables' IN $exact_scopes) OR (n:SDAField AND 'fields' IN $exact_scopes) OR (n:SDATask AND 'tasks' IN $exact_scopes))
            AND (toLower(n.name) = toLower($query) OR toLower(coalesce(n.database,'') + '.' + n.name) = toLower($query) OR (n:SDATable AND n.catalog IS NOT NULL AND toLower(n.catalog + '.' + n.database + '.' + n.name) = toLower($query)))
            AND $category IS NULL
          RETURN 'exact' AS source, properties(n) AS item ORDER BY n.ref LIMIT $limit
          UNION ALL
          MATCH (n:SDAMetricDefinition {{generation:$generation}})
          WHERE 'metrics' IN $scopes AND $alias_term <> ''
            AND toLower(trim(n.name)) = $alias_term
            AND ($category IS NULL OR $category IN coalesce(n.evidence_categories, []))
          RETURN 'exact' AS source, properties(n) AS item ORDER BY n.ref LIMIT $limit
          UNION ALL
          MATCH (n:SDAMetricDefinition {{generation:$generation}})
          WHERE 'metrics' IN $scopes AND $alias_term <> ''
            AND $alias_term IN [toLower(n.ref), toLower(n.canonical_ref),
                toLower(substring(coalesce(n.canonical_ref, n.ref), 7)), toLower(trim(n.legacy_key))]
            AND ($category IS NULL OR $category IN coalesce(n.evidence_categories, []))
          RETURN 'metric_alias' AS source, properties(n) AS item ORDER BY n.ref LIMIT $limit
          UNION ALL
          MATCH (n:SDAConcept {{generation:$generation}})
          WHERE 'concepts' IN $exact_scopes AND $category IS NULL AND $alias_term <> ''
            AND (toLower(trim(n.name)) = $alias_term
              OR any(s IN coalesce(n.synonyms, []) WHERE toLower(trim(s)) = $alias_term))
          WITH n ORDER BY n.ref
          WITH collect(n) AS matches
          RETURN 'alias' AS source, {{
            hits: [n IN matches[..$limit] | properties(n)],
            refs: [n IN matches | n.ref]
          }} AS item
          UNION ALL
          {read_index}
          CALL db.index.fulltext.queryNodes(knowledgeIndex, $term) YIELD node, score
          WHERE node.generation = $generation AND ((node:SDATable AND 'tables' IN $scopes) OR (node:SDAField AND 'fields' IN $scopes) OR (node:SDATask AND 'tasks' IN $scopes) OR (node:SDAChunk AND 'docs' IN $scopes) OR (node:SDAConcept AND 'concepts' IN $scopes) OR (node:SDAMetricDefinition AND 'metrics' IN $scopes))
            AND ($category IS NULL OR node.category = $category
              OR (node:SDAMetricDefinition AND $category IN coalesce(node.evidence_categories, [])))
            AND (NOT node:SDAChunk OR ({_cypher_chunk_visible("node")}))
          RETURN 'fulltext' AS source, properties(node) AS item ORDER BY score DESC LIMIT $limit
        }} RETURN source, item"""
        return execute(
            read_graph(values),
            lexical_query,
            {
                **params,
                "knowledge_v1": knowledge_fulltext.INDEX_V1,
                "knowledge_v2": knowledge_fulltext.INDEX_V2,
                "knowledge_v3": knowledge_fulltext.INDEX_V3,
            },
        )

    def semantic():
        predicate = 'metadata["generation"] == ' + json.dumps(generation)
        predicate += ' and metadata["scope"] in ' + json.dumps(search_scopes)
        if category is not None:
            category_literal = json.dumps(category, ensure_ascii=False)
            category_predicate = 'metadata["category"] == ' + category_literal
            if scope == "all":
                category_predicate += (
                    ' or (metadata["scope"] == "metrics" and '
                    f'json_contains(metadata["evidence_categories"], {category_literal}))'
                )
            predicate += f" and ({category_predicate})"
        if "docs" in search_scopes:
            doc_filter = _milvus_chunk_visible(hidden, excluded_source)
            if doc_filter:
                predicate += f' and (metadata["scope"] != "docs" or ({doc_filter}))'
        try:
            client = read_vectors(values)
            _count_round_trip("milvus")
            hits = client.search(
                collection_name=collection_name(values),
                data=[vector.tolist()],
                limit=candidate_limit,
                filter=predicate,
                output_fields=["metadata"],
                search_params={"metric_type": "COSINE"},
            )
        except Exception as exc:
            if _collection_missing(exc):
                logger.warning(
                    "Vector search degraded: Milvus collection %s for generation %s "
                    "does not exist",
                    collection_name(values),
                    generation,
                )
                return []
            if not _unavailable(exc):
                raise
            raise StorageUnavailable("Milvus storage is unavailable") from exc
        return [hit["entity"]["metadata"] for hit in hits[0]]

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(copy_context().run, lexical)
        b = pool.submit(semantic)
        rows, vectors = a.result(), b.result()
    sources = {"exact": [], "alias": [], "fulltext": [], "vector": vectors, "graph": []}
    alias_refs = set()
    metric_aliases = []
    for row in rows:
        source, item = row["source"], row["item"]
        if source == "alias":
            sources["alias"] = item["hits"]
            alias_refs.update(item["refs"])
        elif source == "metric_alias":
            metric_aliases.append(item)
        else:
            sources[source].append(item)
    # Whole metric identifiers are authoritative; keep them above incidental
    # multi-channel hits even when this generation has no metric vectors yet.
    sources["alias"].extend(metric_aliases)
    if scope == "metrics":
        exact_refs = {item["ref"] for item in sources["exact"]}
        sources["exact"][:0] = [
            item for item in metric_aliases if item["ref"] not in exact_refs
        ]
    fused_seeds = [x["ref"] for x in fuse(sources, max(10, top_k))]
    # Exact fields are graph seeds in metrics scope even when generic names
    # (for example created_at on many tables) exhaust the fused seed budget.
    seeds = (
        list(dict.fromkeys([x["ref"] for x in sources["exact"]] + fused_seeds))
        if scope == "metrics"
        else fused_seeds
    )
    graph_matches = {}
    mapped_targets = {}
    mapped_tables = {}
    has_maps_to = False
    # docs scope has no graph-visible branch: structural rows require a
    # non-docs neighbour and mapping rows target physical entities. Skipping
    # the query keeps the docs path within the ADR-0002 round-trip budget.
    if seeds and scope != "docs":
        rows = execute(
            read_graph(values),
            f"""CALL {{
              MATCH (c:SDAConcept {{generation:$generation}})-[m:MAPS_TO]->(:SDAEntity {{generation:$generation}})
              RETURN count(m) > 0 AS has_maps_to
            }}
            MATCH (seed:SDAEntity {{generation:$generation}}) WHERE seed.ref IN $seeds
            CALL {{
              WITH seed
              MATCH (seed)-[:HAS_FIELD|PRODUCES|DEPENDS_ON|HAS_METRIC]-(n:SDAEntity {{generation:$generation}})
              RETURN n AS item, null AS concept_ref, null AS concept_name,
                null AS mapping_description, null AS mapping_condition,
                null AS mapping_is_primary, null AS target_ref, null AS table_ref,
                null AS mapping_target, 'structural' AS row_kind,
                (((n:SDATable AND 'tables' IN $scopes) OR (n:SDAField AND 'fields' IN $scopes)
                  OR (n:SDATask AND 'tasks' IN $scopes) OR (n:SDAChunk AND 'docs' IN $scopes AND {_cypher_chunk_visible("n")})
                  OR (n:SDAMetricDefinition AND 'metrics' IN $scopes)
                  OR (n:SDAConcept AND seed:SDAMetricDefinition AND 'concepts' IN $scopes))
                  AND ($category IS NULL OR n.category = $category
                    OR (n:SDAMetricDefinition AND $category IN coalesce(n.evidence_categories, [])))) AS visible
              UNION
              WITH seed
              MATCH (seed:SDATable)-[:HAS_DOCUMENT]->(:SDADocument {{generation:$generation}})-[:HAS_CHUNK]->(n:SDAChunk {{generation:$generation}})
              WHERE 'docs' IN $scopes AND ($category IS NULL OR n.category = $category)
                AND {_cypher_chunk_visible("n")}
              RETURN n AS item, null AS concept_ref, null AS concept_name,
                null AS mapping_description, null AS mapping_condition,
                null AS mapping_is_primary, null AS target_ref, null AS table_ref,
                null AS mapping_target, 'structural' AS row_kind,
                true AS visible
              UNION
              WITH seed
              MATCH (seed:SDAChunk)<-[:HAS_CHUNK]-(:SDADocument {{generation:$generation}})<-[:HAS_DOCUMENT]-(n:SDATable {{generation:$generation}})
              WHERE {_cypher_chunk_visible("seed")}
              RETURN n AS item, null AS concept_ref, null AS concept_name,
                null AS mapping_description, null AS mapping_condition,
                null AS mapping_is_primary, null AS target_ref, null AS table_ref,
                null AS mapping_target, 'structural' AS row_kind,
                ('tables' IN $scopes AND ($category IS NULL OR n.category = $category)) AS visible
              UNION
              WITH seed
              MATCH (seed:SDAConcept {{generation:$generation}})-[m:MAPS_TO]->(n:SDAEntity {{generation:$generation}})
              WHERE n:SDAField OR n:SDATable
              OPTIONAL MATCH (n)<-[:HAS_FIELD]-(t:SDATable {{generation:$generation}})
              RETURN CASE WHEN $scopes = ['tables'] THEN coalesce(t, n) ELSE n END AS item,
                seed.ref AS concept_ref, seed.name AS concept_name,
                m.description AS mapping_description, m.condition AS mapping_condition,
                m.is_primary AS mapping_is_primary, n.ref AS target_ref,
                coalesce(t.ref, n.ref) AS table_ref, n AS mapping_target,
                'mapping' AS row_kind, true AS visible
              UNION
              WITH seed
              MATCH (concept:SDAConcept {{generation:$generation}})-[m:MAPS_TO]->(seed:SDAEntity {{generation:$generation}})
              WHERE seed:SDAField OR seed:SDATable
              OPTIONAL MATCH (seed)<-[:HAS_FIELD]-(t:SDATable {{generation:$generation}})
              RETURN concept AS item, concept.ref AS concept_ref, concept.name AS concept_name,
                m.description AS mapping_description, m.condition AS mapping_condition,
                m.is_primary AS mapping_is_primary, seed.ref AS target_ref,
                coalesce(t.ref, seed.ref) AS table_ref, seed AS mapping_target,
                'mapping' AS row_kind, true AS visible
              UNION
              WITH seed
              MATCH (seed:SDATable {{generation:$generation}})-[:HAS_FIELD]->(field:SDAField {{generation:$generation}})<-[m:MAPS_TO]-(concept:SDAConcept {{generation:$generation}})
              RETURN concept AS item, concept.ref AS concept_ref, concept.name AS concept_name,
                m.description AS mapping_description, m.condition AS mapping_condition,
                m.is_primary AS mapping_is_primary, field.ref AS target_ref,
                seed.ref AS table_ref, field AS mapping_target,
                'mapping' AS row_kind, true AS visible
              UNION
              WITH seed
              RETURN null AS item, null AS concept_ref, null AS concept_name,
                null AS mapping_description, null AS mapping_condition,
                null AS mapping_is_primary, null AS target_ref, null AS table_ref,
                null AS mapping_target, 'none' AS row_kind, true AS visible
            }}
            WITH seed, has_maps_to, {{
              item:item, concept_ref:concept_ref, concept_name:concept_name,
              mapping_description:mapping_description, mapping_condition:mapping_condition,
              mapping_is_primary:mapping_is_primary, target_ref:target_ref,
              table_ref:table_ref, row_kind:row_kind, visible:visible
            }} AS row, mapping_target
            WHERE row.row_kind = 'none' OR row.visible
            // Prioritize matching physical targets before slicing each mapping list.
            WITH seed, has_maps_to, row,
              CASE WHEN row.row_kind = 'mapping' AND any(term IN $mapping_terms WHERE
                toLower(coalesce(mapping_target.name, '') + ' ' +
                        coalesce(mapping_target.comment, '') + ' ' +
                        coalesce(mapping_target.description, '') + ' ' +
                        coalesce(row.mapping_description, '') + ' ' +
                        coalesce(row.mapping_condition, '')) CONTAINS term)
              THEN 0 ELSE 1 END AS mapping_relevance
            WITH seed, has_maps_to, row
            ORDER BY seed.ref,
              CASE row.row_kind WHEN 'structural' THEN 0 WHEN 'mapping' THEN 1 ELSE 2 END,
              mapping_relevance,
              CASE WHEN row.mapping_is_primary THEN 0 ELSE 1 END,
              coalesce(row.item.ref, ''), coalesce(row.concept_ref, ''), coalesce(row.target_ref, ''),
              coalesce(row.mapping_description, ''), coalesce(row.mapping_condition, '')
            WITH seed, has_maps_to, collect(row) AS all_rows
            WITH seed, has_maps_to,
              [r IN all_rows WHERE r.row_kind = 'structural'][..$limit] AS structural,
              [r IN all_rows WHERE r.row_kind = 'mapping'][..$mapping_limit] AS mapped
            WITH seed, has_maps_to, structural + mapped AS selected
            // Carry the generation's mapping flag even when this seed has no hits.
            UNWIND CASE WHEN size(selected) = 0 THEN [null] ELSE selected END AS row
            RETURN seed.ref AS seed_ref,
              CASE WHEN row.item IS NULL THEN null ELSE properties(row.item) END AS item,
              row.concept_ref AS concept_ref, row.concept_name AS concept_name,
              row.mapping_description AS mapping_description,
              row.mapping_condition AS mapping_condition,
              row.mapping_is_primary AS mapping_is_primary,
              row.target_ref AS target_ref, row.table_ref AS table_ref,
              row.row_kind AS row_kind, has_maps_to AS has_maps_to""",
            {
                **params,
                "limit": graph_limit,
                "mapping_limit": MAPPING_EXPANSION_LIMIT,
                "mapping_terms": mapping_terms,
                "scopes": scopes,
                "seeds": seeds,
            },
        )
        for row in rows:
            has_maps_to = has_maps_to or bool(row.get("has_maps_to"))
            item = row.get("item")
            if not item:
                continue
            concept_ref = row.get("concept_ref")
            if concept_ref:
                match = {
                    "name": row.get("concept_name"),
                    "concept_ref": concept_ref,
                    "description": row.get("mapping_description"),
                    "condition": row.get("mapping_condition"),
                    "is_primary": bool(row.get("mapping_is_primary", False)),
                }
                target_ref = row.get("target_ref")
                table_ref = row.get("table_ref")
                for ref in {concept_ref, target_ref, table_ref}:
                    if ref:
                        graph_matches.setdefault(ref, []).append(match)
                if target_ref:
                    mapped_targets.setdefault(target_ref, set()).add(concept_ref)
                if table_ref:
                    mapped_tables.setdefault(table_ref, set()).add(concept_ref)
        for ref, matches in graph_matches.items():
            graph_matches[ref] = _merge_concept_matches(matches)
        seed_order = {ref: i for i, ref in enumerate(seeds)}
        candidates = {}
        for row in rows:
            item = row.get("item")
            if not item or not _item_in_scopes(item, scopes):
                continue
            matches = graph_matches.get(item["ref"], [])
            key = (
                seed_order.get(row.get("seed_ref"), len(seeds)),
                _mapping_relevance(item, matches, query),
                0 if any(match["is_primary"] for match in matches) else 1,
                item["ref"],
            )
            current = candidates.get(item["ref"])
            if current is None or key < current[0]:
                candidates[item["ref"]] = (key, item)
        sources["graph"] = [
            {**item, "concept_matches": graph_matches.get(item["ref"], [])}
            for _, item in sorted(candidates.values(), key=lambda pair: pair[0])
        ]
    if scope in {"tables", "metrics"}:
        for source in ("exact", "alias", "fulltext", "vector"):
            sources[source] = [
                item for item in sources[source] if _item_in_scopes(item, scopes)
            ]
    weights = {**SOURCE_WEIGHTS, "graph": 1.5} if scope == "tables" else SOURCE_WEIGHTS
    fusion_limit = (
        sum(len(items) for items in sources.values())
        if scope == "tables"
        else graph_limit * 4
    )
    results = fuse(sources, fusion_limit, weights)
    # A shared alias can be absent from a candidate's sources after the
    # lexical limit, even when other channels still return that candidate.
    # The cap only lowers high confidence; it must not raise a low one.
    # Exact matches are authoritative and must not be demoted.
    if len(alias_refs) > 1:
        shared_targets = {
            ref for ref, concepts in mapped_targets.items() if concepts & alias_refs
        }
        shared_tables = {
            ref for ref, concepts in mapped_tables.items() if concepts & alias_refs
        }
        for item in results:
            if (
                item["confidence"] == "high"
                and "exact" not in item["sources"]
                and (
                    item["ref"] in alias_refs
                    or (
                        has_maps_to
                        and (
                            (item["type"] == "table" and item["ref"] in shared_tables)
                            or (
                                item["type"] == "field"
                                and item["ref"] in shared_targets
                            )
                        )
                    )
                    or (
                        not has_maps_to
                        and item["type"] == "table"
                        and {"fulltext", "vector"}.issubset(item["sources"])
                    )
                )
            ):
                item["confidence"] = "medium"
    if scope == "tables":
        results.sort(
            key=lambda item: (
                "exact" not in item["sources"],
                -item["score"],
                item["ref"],
            )
        )
        if 0 < len(results) < top_k:
            # An unrelated chunk hit must not disable a direct table's fallback.
            doc_seeded = any(ref.startswith("document:") for ref in seeds)
            table_seeds = [
                item["ref"]
                for item in results
                if not doc_seeded or item["sources"] != ["graph"]
            ]
            if table_seeds:
                existing_refs = [item["ref"] for item in results]
                results.extend(
                    _related_table_hits(
                        values,
                        generation,
                        table_seeds,
                        existing_refs,
                        top_k - len(results),
                    )
                )
    for item in results:
        item["concept_matches"] = graph_matches.get(item["ref"], [])
    pre_rerank_candidates: tuple[dict, ...] = ()
    if capture_pre_rerank_limit is not None:
        captured = mark_ambiguity([dict(item) for item in results], query)[
            :capture_pre_rerank_limit
        ]
        pre_rerank_candidates = tuple(captured)
    if skip_rerank:
        fingerprint = rerank_client.compute_policy_fingerprint(
            ranking_version=RANKING_VERSION,
            rerank_enabled=project.rerank_enabled,
            config=None,
        )
        outcome = rerank_client.RerankOutcome(
            status="off",
            reason="eval_baseline_capture",
            model=None,
            candidate_count=0,
            elapsed_ms=0.0,
            policy_fingerprint=fingerprint,
        )
    else:
        results, outcome = _maybe_rerank_docs(query, scope, project, values, results)
    rerank_client.log_rerank_outcome(
        outcome, project_id=project.project_id, scope=scope
    )
    final_hits = mark_ambiguity(results, query)[:top_k]
    _expose_knowledge_refs(final_hits)
    for hit in final_hits:
        if hit["type"] == "metric" and isinstance(hit.get("grain_json"), str):
            try:
                hit["grain"] = json.loads(hit["grain_json"])
            except json.JSONDecodeError:
                logger.warning("Invalid metric grain JSON for %s", hit["ref"])
    if subject and (effective_mode == "structured" or hidden):
        _attach_evidence_pointers(
            final_hits, project, subject, hidden=hidden, excluded_source=excluded_source
        )
    return SearchResult(
        hits=final_hits,
        project_id=project.project_id,
        project_type=project.project_type,
        generation=generation,
        ranking_version=RANKING_VERSION,
        rerank_enabled=project.rerank_enabled,
        rerank_status=outcome.status,
        rerank_reason=outcome.reason,
        rerank_model=outcome.model,
        rerank_candidate_count=outcome.candidate_count,
        rerank_elapsed_ms=outcome.elapsed_ms,
        policy_fingerprint=outcome.policy_fingerprint,
        pre_rerank_candidates=pre_rerank_candidates,
    )


_stale_readers = []


def _reset_state_after_fork() -> None:
    """Drop inherited reader caches and locks after a fork (#231)."""
    global _read_lock, _round_trip_lock, _milvus_connection_lock, _milvus_users
    _read_lock = Lock()
    _round_trip_lock = Lock()
    _milvus_connection_lock = Lock()
    _stale_readers.extend(_read_graphs.values())
    _stale_readers.extend(_read_vectors.values())
    _read_graphs.clear()
    _read_vectors.clear()
    _milvus_users = 0


os.register_at_fork(after_in_child=_reset_state_after_fork)

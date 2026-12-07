"""Structured knowledge references: parse, map, resolve and index.

A structured entry is addressed as ``knowledge:<id>@<rev>``.  During the
migration period the same content may also be reachable through its generated
``document:`` anchor.  This module owns that two-way mapping so every read
surface uses the same rules.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

KNOWLEDGE_PREFIX = "knowledge:"
_REV = re.compile(r"[0-9a-f]{32}")
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")


@dataclass(frozen=True)
class ParsedRef:
    kind: str
    id: str
    rev: str | None

    @property
    def ref(self) -> str:
        return knowledge_ref(self.id, self.rev) if self.kind == "knowledge" else ""


@dataclass(frozen=True)
class ResolvedKnowledge:
    ref: str
    id: str
    rev: str
    content: str | None
    document_ref: str | None
    state: dict[str, Any]
    retired: bool
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "id": self.id,
            "rev": self.rev,
            "content": self.content,
            "document_ref": self.document_ref,
            "state": self.state,
            "retired": self.retired,
            "source": self.source,
        }


def parse_ref(value: str) -> ParsedRef:
    """Split ``kind:id@rev`` without treating an unterminated suffix as a rev."""
    if not isinstance(value, str) or ":" not in value:
        raise ValueError(f"Invalid reference: {value!r}")
    kind, _, body = value.partition(":")
    if not kind or not body:
        raise ValueError(f"Invalid reference: {value!r}")
    identifier, at, rev = body.rpartition("@")
    if not at:
        return ParsedRef(kind, body, None)
    if not identifier or not rev:
        raise ValueError(f"Invalid reference: {value!r}")
    return ParsedRef(kind, identifier, rev)


def knowledge_ref(entry_id: str, rev: str | None = None) -> str:
    value = KNOWLEDGE_PREFIX + quote(str(entry_id), safe="/._-")
    if rev:
        value += "@" + quote(str(rev), safe="")
    return value


def knowledge_document_ref(entry_id: str) -> str:
    """Return the generated ``document:`` anchor for a knowledge rule entry."""
    from .markdown import doc_ref

    return doc_ref("model", f"{entry_id}.md")


def metrics_document_ref() -> str:
    """Return the generated document that carries confirmed override metrics."""
    from .markdown import doc_ref
    from .semantic_overrides import (
        OVERRIDE_METRICS_CATEGORY,
        OVERRIDE_METRICS_DOC_PATH,
    )

    return doc_ref(OVERRIDE_METRICS_CATEGORY, OVERRIDE_METRICS_DOC_PATH)


def status(data: Mapping[str, Any] | None = None, *, retired: bool = False) -> dict:
    """Derive the lifecycle/credibility/review stamp carried by a reference."""
    data = data or {}
    raw = data.get("state")
    state = raw if isinstance(raw, Mapping) else {}
    lifecycle = state.get("lifecycle") or "active"
    if retired or data.get("deleted") or data.get("deprecated"):
        lifecycle = "retired"
    credibility = state.get("credibility") or (
        "verified" if data.get("verified_by_human", True) else "inferred"
    )
    review = dict(state.get("review") or {})
    review.setdefault("status", "none")
    return {
        "lifecycle": lifecycle,
        "credibility": credibility,
        "review": review,
    }


def entry(
    entry_id: str,
    rev: str | None,
    *,
    document_ref: str | None = None,
    data: Mapping[str, Any] | None = None,
    retired: bool = False,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "id": entry_id,
        "rev": rev,
        "ref": knowledge_ref(entry_id, rev),
        "state": status(data, retired=retired),
    }
    if document_ref:
        result["document_ref"] = document_ref
    return result


def entries_from_data(data: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Decode the ``knowledge`` metadata from a record or a graph property."""
    if not isinstance(data, Mapping):
        return []
    value = data.get("knowledge")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return []
    if not isinstance(value, list):
        return []
    result = []
    for item in value:
        if isinstance(item, Mapping) and isinstance(item.get("ref"), str):
            result.append(dict(item))
    return result


def entries_for_model(kind: str, data: Mapping[str, Any], revision: Any) -> list[dict]:
    """Return per-entry id/rev metadata for one model aggregate revision."""
    rev = getattr(revision, "rev", None)
    if kind == "knowledge":
        topic = data["id"]
        rules = data.get("rules") or []
        if not rules:
            return [entry(topic, rev)]
        return [
            entry(
                f"{topic}/{rule['id']}",
                rev,
                document_ref=knowledge_document_ref(f"{topic}/{rule['id']}"),
                data=rule,
            )
            for rule in rules
        ]
    if kind == "overrides":
        if data.get("deleted") is True:
            return []
        document_ref = (
            metrics_document_ref() if data.get("section") == "metrics" else None
        )
        return [
            entry(
                str(data["id"]),
                rev,
                document_ref=document_ref,
                data=data.get("value") or {},
            )
        ]
    return []


def entry_for_override(
    section: str,
    key: str,
    revision: Any,
    *,
    fallback_id: str | None = None,
) -> dict[str, Any]:
    if revision is None:
        entry_id = fallback_id or f"{section}.{key}"
        return entry(entry_id, None, data={})
    return entries_for_model("overrides", revision.data, revision)[0]


def _valid_model_path(entry_id: str) -> bool:
    if not _SAFE_ID.fullmatch(entry_id):
        return False
    parts = PurePosixPath(entry_id).parts
    return bool(parts) and all(part not in {"", ".", "..", ".git"} for part in parts)


def _knowledge_paths(root: Path):
    from . import revisions

    return list(revisions.active_entries(root, kind="knowledge"))


def _resolve_rule(parsed: ParsedRef, root: Path) -> ResolvedKnowledge | None:
    from . import revisions

    for path, head in _knowledge_paths(root):
        topic = head.data.get("id")
        if not isinstance(topic, str):
            continue
        if parsed.id != topic and not parsed.id.startswith(topic + "/"):
            continue
        if parsed.rev is None:
            current = head
        else:
            current = next(
                (
                    item
                    for item in revisions.history(root, path)
                    if item.rev == parsed.rev
                ),
                None,
            )
            if current is None:
                continue
        retired = current.rev != head.rev
        rule_id = parsed.id[len(topic) + 1 :] if parsed.id != topic else None
        rules = {item["id"]: item for item in current.data.get("rules") or []}
        rule = rules.get(rule_id) if rule_id is not None else None
        if parsed.rev is None and rule is None and rule_id is not None:
            # A removed rule still resolves from its last published revision.
            for historical in reversed(revisions.history(root, path)):
                rules = {
                    item["id"]: item for item in historical.data.get("rules") or []
                }
                if rule_id in rules:
                    current = historical
                    retired = True
                    rule = rules[rule_id]
                    break
        if rule_id is not None and rule is None:
            continue
        content = None
        if rule is not None:
            content = f"# {rule['kind']}: {rule['id']}\n\n{rule['content']}"
        document_ref = (
            knowledge_document_ref(parsed.id) if rule_id is not None else None
        )
        return ResolvedKnowledge(
            ref=knowledge_ref(parsed.id, current.rev),
            id=parsed.id,
            rev=current.rev,
            content=content,
            document_ref=document_ref,
            state=status(rule, retired=retired),
            retired=retired,
            source=path.as_posix(),
        )
    return None


def _override_path(entry_id: str) -> Path | None:
    if not _valid_model_path(entry_id):
        return None
    return Path("model/overrides") / f"{entry_id}.yaml"


def _resolve_override(parsed: ParsedRef, root: Path) -> ResolvedKnowledge | None:
    from . import revisions

    path = _override_path(parsed.id)
    if path is None:
        return None
    try:
        head = revisions.read(root, path)
    except ValueError:
        return None
    if head is None:
        return None
    if parsed.rev is None:
        current = head
    else:
        try:
            current = revisions.read(root, path, rev=parsed.rev)
        except KeyError:
            return None
    if current is None:
        return None
    retired = current.rev != head.rev or current.data.get("deleted") is True
    document_ref = (
        metrics_document_ref() if current.data.get("section") == "metrics" else None
    )
    value = current.data.get("value")
    content = json.dumps(
        {
            "section": current.data.get("section"),
            "key": current.data.get("key"),
            "value": value,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return ResolvedKnowledge(
        ref=knowledge_ref(parsed.id, current.rev),
        id=parsed.id,
        rev=current.rev,
        content=content,
        document_ref=document_ref,
        state=status(current.data, retired=retired),
        retired=retired,
        source=path.as_posix(),
    )


def resolve_knowledge_ref(root: Path, ref: str) -> ResolvedKnowledge:
    """Resolve a structured reference against the source revision chain.

    A superseded or deleted entry resolves successfully with
    ``state.lifecycle == "retired"``; callers render its history instead of
    reporting a missing reference.
    """
    parsed = parse_ref(ref)
    if parsed.kind != "knowledge" or not _valid_model_path(parsed.id):
        raise ValueError(f"Invalid knowledge reference: {ref!r}")
    if parsed.rev is not None and not _REV.fullmatch(parsed.rev):
        raise ValueError(f"Invalid knowledge reference: {ref!r}")
    resolved = _resolve_override(parsed, Path(root)) or _resolve_rule(
        parsed, Path(root)
    )
    if resolved is None:
        raise KeyError(ref)
    return resolved


def knowledge_reference_index(root: Path) -> dict[str, dict]:
    """Index structured entries by id, revision and generated document.

    T18 will persist turn/search attribution keyed by ``(id, rev)``; this
    read-side index is the current source for "which documents cite this
    entry".  The reverse "which answers cite this entry" query will be added
    on top of that persisted attribution without changing these keys.
    """
    from . import revisions

    by_id: dict[str, list[dict]] = {}
    by_rev: dict[str, list[dict]] = {}
    by_document: dict[str, list[dict]] = {}
    for kind in ("knowledge", "overrides"):
        for path, head in revisions.active_entries(root, kind=kind):
            for revision in revisions.history(root, path):
                for entry in entries_for_model(kind, revision.data, revision):
                    state = dict(entry.get("state") or {})
                    retired = revision.rev != head.rev or (
                        state.get("lifecycle") == "retired"
                    )
                    if retired:
                        state["lifecycle"] = "retired"
                    item = {**entry, "state": state, "retired": retired}
                    by_id.setdefault(item["id"], []).append(item)
                    by_rev.setdefault(revision.rev, []).append(item)
                    if document_ref := item.get("document_ref"):
                        by_document.setdefault(document_ref, []).append(item)
    for index in (by_id, by_rev, by_document):
        for key in index:
            index[key].sort(key=lambda item: (item["rev"] or "", item["id"]))
    return {"by_id": by_id, "by_rev": by_rev, "by_document": by_document}


def knowledge_refs_for_document(root: Path, document_ref: str) -> list[dict]:
    index = knowledge_reference_index(Path(root))
    return list(index["by_document"].get(document_ref, []))

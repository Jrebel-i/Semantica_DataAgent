"""Compare published Markdown with structured entries at their T11 anchors."""

from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from fastapi import HTTPException
from pydantic import BaseModel

from . import revisions, source_directory
from .knowledge_refs import (
    entries_for_model,
    entries_from_data,
    knowledge_ref,
    metrics_document_ref,
)
from .markdown import doc_ref, source_lines
from .semantic_overrides import _render_metrics_markdown
from .source_freeze import FreezeWriteBlocked, guard_source_paths


class DocumentCoexistence(BaseModel):
    entries: list[str]
    divergent: bool | None


@dataclass
class EntryProjection:
    ref: str
    id: str
    content: str | None


def _eligible_refs(refs: set[str]) -> set[str]:
    return {
        ref
        for ref in refs
        if ref.startswith("document:model/") or ref == metrics_document_ref()
    }


def _rule_projections(root: Path, refs: set[str]) -> dict[str, list[EntryProjection]]:
    projections = {}
    for path, head in revisions.active_entries(root, kind="knowledge"):
        prefix = doc_ref("model", f"{head.data['id']}/")
        remaining = {ref for ref in refs if ref.startswith(prefix)}
        if not remaining:
            continue

        def collect(
            revision: revisions.Revision, missing: set[str], *, current: bool
        ) -> None:
            rules = revision.data["rules"]
            if not rules:
                return
            for rule, entry in zip(
                rules,
                entries_for_model("knowledge", revision.data, revision),
                strict=True,
            ):
                anchor = entry["document_ref"]
                if anchor not in missing:
                    continue
                active = current and entry["state"]["lifecycle"] != "retired"
                content = (
                    f"# {rule['kind']}: {rule['id']}\n\n{rule['content']}"
                    if active
                    else None
                )
                projections[anchor] = [
                    EntryProjection(entry["ref"], entry["id"], content)
                ]
                missing.remove(anchor)

        collect(head, remaining, current=True)
        if remaining and head.supersedes_rev:
            for historical in reversed(revisions.history(root, path)[:-1]):
                collect(historical, remaining, current=False)
                if not remaining:
                    break
    return projections


def structured_projections(
    root: Path, refs: set[str]
) -> dict[str, list[EntryProjection]]:
    rule_refs = {ref for ref in refs if ref.startswith("document:model/")}
    projections = _rule_projections(root, rule_refs) if rule_refs else {}
    metrics_ref = metrics_document_ref()
    if metrics_ref in refs:
        metrics = []
        for _, revision in revisions.active_entries(root, kind="overrides"):
            data = revision.data
            if data.get("section") != "metrics":
                continue
            content = (
                None
                if data.get("deleted")
                else _render_metrics_markdown({data["key"]: data["value"]})
            )
            metrics.append(
                EntryProjection(
                    knowledge_ref(data["id"], revision.rev), data["id"], content
                )
            )
        if metrics:
            projections[metrics_ref] = metrics
    return projections


def current_projections(
    source: str | None, refs: set[str]
) -> dict[str, list[EntryProjection]] | None:
    refs = _eligible_refs(refs)
    if source is None or not refs:
        return {}
    try:
        with source_directory.consistent_read(source) as root:
            return structured_projections(root, refs) if root.is_dir() else None
    except (OSError, ValueError):
        return None


def _metric_sections(content: str) -> list[str]:
    _, *sections = "\n".join(source_lines(content)).split("\n## ")
    return [section.strip("\n") for section in sections]


def _metrics_diverge(document: dict, projections: list[EntryProjection]) -> bool | None:
    published = {entry.get("id") for entry in entries_from_data(document)}
    sections = _metric_sections(document["content"])
    compared = False
    for projection in projections:
        if projection.content is None:
            if projection.id in published:
                return True
            continue
        expected = (
            "\n".join(source_lines(projection.content))
            .partition("\n## ")[2]
            .strip("\n")
        )
        heading = expected.partition("\n")[0]
        # An unpublished metric with no corresponding Markdown heading is not
        # a counterpart. A published identity still matches after a rename.
        if projection.id not in published and not any(
            section.partition("\n")[0] == heading for section in sections
        ):
            continue
        compared = True
        if expected not in sections:
            return True
    return False if compared else None


def compare_document(
    document: dict, projections: dict[str, list[EntryProjection]] | None
) -> dict | None:
    ref = document["ref"]
    projection = (projections or {}).get(ref)
    if projection is None:
        refs = sorted({entry["ref"] for entry in entries_from_data(document)})
        if refs or (projections is None and _eligible_refs({ref})):
            return {"entries": refs, "divergent": None}
        return None

    if ref == metrics_document_ref():
        divergent = _metrics_diverge(document, projection)
    elif (content := projection[0].content) is not None:
        divergent = source_lines(document["content"]) != source_lines(content)
    else:
        divergent = None
    return DocumentCoexistence(
        entries=sorted(entry.ref for entry in projection), divergent=divergent
    ).model_dump()


def path_document_ref(category_root: PurePosixPath, path: PurePosixPath) -> str | None:
    if not path.is_relative_to(category_root):
        return None
    parts = path.relative_to(category_root).parts
    if len(parts) < 2:
        return None
    return doc_ref(parts[0], "/".join(parts[1:]))


def reject_structured_markdown_write(
    root: Path,
    category_root: PurePosixPath,
    paths: list[PurePosixPath],
    *,
    replacing: PurePosixPath | None = None,
) -> None:
    candidates = set(paths)
    if replacing is not None:
        directory = source_directory.safe(root, replacing)
        if directory.is_dir():
            candidates.update(
                PurePosixPath(path.relative_to(root))
                for path in directory.rglob("*.md")
            )
    refs = _eligible_refs(
        {ref for path in candidates if (ref := path_document_ref(category_root, path))}
    )
    if refs and structured_projections(root, refs):
        raise HTTPException(409, "已结构化，修改走条目/纠错")


class MarkdownWriteLock(BaseModel):
    code: str
    source_commit: str | None = None


def markdown_write_lock(
    root: Path, paths: list[PurePosixPath], project_id: str
) -> MarkdownWriteLock | None:
    try:
        guard_source_paths(
            root, paths, operation="source_upload", project_id=project_id
        )
    except FreezeWriteBlocked as exc:
        return MarkdownWriteLock.model_validate(exc.detail)
    return None

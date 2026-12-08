"""Compare published Markdown with the current structured entries at its T11 anchor."""

from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from fastapi import HTTPException
from pydantic import BaseModel

from . import revisions, source_directory
from .canonical import validate_model_entry
from .knowledge_refs import entries_for_model, entries_from_data, metrics_document_ref
from .markdown import doc_ref
from .semantic_overrides import _render_metrics_markdown
from .source_freeze import FreezeWriteBlocked, guard_source_paths


class DocumentCoexistence(BaseModel):
    entries: list[str]
    divergent: bool | None


@dataclass
class StructuredProjection:
    entries: list[str]
    content: str


def structured_projections(root: Path) -> dict[str, StructuredProjection]:
    projections = {}
    for path, revision in revisions.active_entries(root, kind="knowledge"):
        projected = validate_model_entry("knowledge", revision.data, str(path))
        entries = {
            item["document_ref"]: item["ref"]
            for item in entries_for_model("knowledge", revision.data, revision)
            if "document_ref" in item
        }
        for record in projected:
            ref = doc_ref(record.data["category"], record.data["path"])
            projections[ref] = StructuredProjection(
                [entries[ref]], record.data["content"]
            )

    metrics = {}
    metric_refs = []
    for _, revision in revisions.active_entries(root, kind="overrides"):
        data = revision.data
        if data.get("section") != "metrics" or data.get("deleted"):
            continue
        metrics[data["key"]] = data["value"]
        metric_refs.extend(
            item["ref"] for item in entries_for_model("overrides", data, revision)
        )
    if metrics:
        projections[metrics_document_ref()] = StructuredProjection(
            sorted(metric_refs), _render_metrics_markdown(dict(sorted(metrics.items())))
        )
    return projections


def published_projections(source: str | None) -> dict[str, StructuredProjection]:
    if source is None:
        return {}
    with source_directory.consistent_read(source) as root:
        return structured_projections(root)


def compare_document(
    document: dict, projections: dict[str, StructuredProjection]
) -> dict | None:
    ref = document["ref"]
    projection = projections.get(ref)
    if projection is None:
        refs = sorted({entry["ref"] for entry in entries_from_data(document)})
        return {"entries": refs, "divergent": None} if refs else None

    def normalized(markdown: str) -> str:
        return "\n".join(markdown.splitlines()).strip("\n")

    legacy, structured = normalized(document["content"]), normalized(projection.content)
    if ref == metrics_document_ref():
        # Metric order is display-only. Compare the rendered sections as a group.
        def sections(markdown: str) -> tuple[str, list[str]]:
            title, *metrics = markdown.split("\n## ")
            return title, sorted(metrics)

        divergent = sections(legacy) != sections(structured)
    else:
        divergent = legacy != structured
    return DocumentCoexistence(
        entries=projection.entries, divergent=divergent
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
    refs = {path_document_ref(category_root, path) for path in candidates}
    refs.discard(None)
    if refs and refs.intersection(structured_projections(root)):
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

"""Bounded, visible document references for extraction batches."""

import posixpath
import re
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from . import document_api, document_migration, project_context
from .markdown import doc_ref, section_body, source_lines
from .semantic_overrides import scrub_document_model_text

_LINK = re.compile(
    r"\[\[([^\]|]+)(?:\|([^\]]*))?\]\]|(?<!!)\[([^\]]+)\]\(([^\s)]+)(?:\s+[^)]*)?\)|(?<![\w:])document:[^\s<>\]\[()，。；、]+"
)


IMPLICIT_HINTS = ("参见", "详见", "参照", "口径见")
IMPLICIT_PATTERNS = (re.compile(r"同[^\n。；]*口径"), re.compile(r"按[^\n。；]*执行"))


def implicit_request(chunks, static_references, *, enabled=True):
    if not enabled or static_references:
        return None
    if any(
        any(hint in chunk["content"] for hint in IMPLICIT_HINTS)
        or any(pattern.search(chunk["content"]) for pattern in IMPLICIT_PATTERNS)
        for chunk in chunks
    ):
        return {"reason": "implicit_agent"}
    return None


@dataclass(frozen=True)
class Reference:
    ref: str
    anchor: str
    source_chunk_ref: str


def references_in_chunk(chunk):
    category, _, path = chunk["document_ref"].removeprefix("document:").partition("/")
    doc = {"category": unquote(category), "path": unquote(path)}
    for match in _LINK.finditer(chunk["content"]):
        wiki = match.group(1) is not None
        target = match.group(1) if wiki else match.group(4) or match.group(0)
        label = match.group(2) if wiki else match.group(3)
        try:
            fragment = unquote(urlsplit(target).fragment)
        except ValueError:
            continue
        ref = document_migration._resolve_link_target(doc, target, wiki)
        # A relative path can leave the category but must stay in the source root.
        if ref is None and not target.startswith("document:"):
            url = urlsplit(target)
            path = unquote(url.path)
            if wiki and path and not path.endswith(".md"):
                path += ".md"
            joined = posixpath.normpath(
                posixpath.join(doc["category"], posixpath.dirname(doc["path"]), path)
            )
            parts = joined.split("/", 1)
            if (
                not url.scheme
                and not url.netloc
                and not joined.startswith(("../", "/"))
                and len(parts) == 2
                and parts[1].endswith(".md")
            ):
                ref = doc_ref(*parts)
        if ref:
            yield Reference(ref, fragment or label or "", chunk["chunk_ref"])


def _anchor(doc, hint):
    sections = doc.get("sections") or []
    if not sections:
        return None

    def normalize(value):
        return re.sub(r"[\W_]+", "", value.casefold())

    wanted = normalize(hint)
    for section in sections:
        title = " / ".join(section.get("section_path") or [])
        text = normalize(title)
        if hint == section.get("ref") or (
            wanted and text and (wanted in text or text in wanted)
        ):
            return section
    return sections[0]


def recall(chunks, read, *, max_docs, max_chars, depth, additional_references=()):
    if not max_docs or not depth:
        return [], 0, False
    seeds = [ref for chunk in chunks for ref in references_in_chunk(chunk)]
    seeds.extend(
        Reference(
            item["doc_ref"], item.get("section_ref") or "", chunks[0]["chunk_ref"]
        )
        for item in additional_references
    )
    hints = {}
    for item in seeds:
        hints.setdefault(item.ref, []).append(item)
    frontier = document_migration.ClosureQueue(hints)
    documents = []
    skipped = 0
    # Bound lookups even when many links point to missing documents.
    lookup_limit = max_docs * 4
    lookups = 0
    truncated = False
    while frontier.queue:
        ref, level = frontier.pop()
        if lookups >= lookup_limit:
            truncated = True
            break
        lookups += 1
        try:
            doc = read(ref)
        except (
            document_api.DocumentNotFound,
            project_context.RetrievalForbidden,
        ):
            skipped += 1
            continue
        sections = []
        for hint in hints[ref]:
            section = _anchor(doc, hint.anchor)
            if section and section["ref"] not in {s["ref"] for s in sections}:
                sections.append(section)
        if not sections:
            continue
        content = "\n\n".join(
            section_body(source_lines(doc["content"]), s["line_start"], s["line_end"])
            for s in sections
        )
        content = scrub_document_model_text(content)
        title = " / ".join(sections[0].get("section_path") or [])
        if (
            len(documents) >= max_docs
            or sum(len(d["content"]) for d in documents) + len(content) > max_chars
        ):
            truncated = True
            break
        documents.append(
            {
                "doc_ref": ref,
                "section_ref": [s["ref"] for s in sections],
                "title": scrub_document_model_text(title),
                "content": content,
                "source_chunk_ref": hints[ref][0].source_chunk_ref,
            }
        )
        if level + 1 < depth:
            for item in references_in_chunk(
                {
                    "document_ref": ref,
                    "content": doc["content"],
                    "chunk_ref": hints[ref][0].source_chunk_ref,
                }
            ):
                if frontier.add(item.ref, level + 1):
                    hints[item.ref] = [item]
                elif frontier.depths[item.ref] > level:
                    hints[item.ref].append(item)
    return documents, skipped, truncated

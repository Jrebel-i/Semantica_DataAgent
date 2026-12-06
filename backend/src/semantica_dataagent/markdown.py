"""Markdown source adapter and deterministic, line-addressable chunks."""

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar
from urllib.parse import quote

from jsonschema import validate

from .canonical import ReadResult, Record
from .refs import bounded_ref


def doc_ref(category, path, counts=None):
    value = "document:" + quote(category, safe="") + "/" + quote(path, safe="/")
    return bounded_ref(value, counts)


def table_name(path):
    match = re.fullmatch(
        r"(?:([^. /]+)\.)?([^. /]+)\.([^. /]+)\.md", Path(path).name, re.IGNORECASE
    )
    if not match:
        return None
    groups = match.groups()
    return groups if groups[0] is not None else groups[1:]


@dataclass(frozen=True)
class SectionInstance:
    doc_ref: str
    section_path: tuple[str, ...]
    section_ordinal: int
    line_start: int
    line_end: int
    anchor_sha256: str

    @property
    def ref(self) -> str:
        identity = json.dumps(
            [self.doc_ref, self.section_path, self.section_ordinal],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return "section:" + hashlib.sha256(identity.encode()).hexdigest()


def source_lines(content: str) -> list[str]:
    """Split LF, CRLF and CR. A final terminator adds no phantom line."""
    if not content:
        return []
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    return normalized.removesuffix("\n").split("\n")


def section_body(lines: list[str], first: int, last: int) -> str:
    """Slice a one-based inclusive range. (1, 0) represents an empty file."""
    return "\n".join(lines[first - 1 : last])


def _heading(line):
    match = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
    if match:
        return len(match[1]), re.sub(r"\s+#+$", "", match[2]).strip()
    return None


def _fence_end(lines, start, token):
    closing = re.compile(r"^\s*" + re.escape(token[0]) + rf"{{{len(token)},}}\s*$")
    end = start + 1
    while end < len(lines) and not closing.match(lines[end]):
        end += 1
    return end


def _headings(lines):
    index = 0
    while index < len(lines):
        fence = _FENCE.match(lines[index])
        if fence:
            index = _fence_end(lines, index, fence[1]) + 1
            continue
        heading = _heading(lines[index])
        if heading:
            yield index, *heading
        index += 1


def _push_heading(stack, level, title):
    while stack and stack[-1][0] >= level:
        stack.pop()
    stack.append((level, title))


_LEGACY_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")


def section_instances(doc_ref: str, content: str) -> list[SectionInstance]:
    """Parse ATX headings outside fences into disjoint original-line ranges.

    Heading lines belong to their own sections. Each next heading ends the
    preceding range, including a child heading. Leading lines belong to the
    empty-path preamble, which also represents a headingless or empty file.
    Ordinals count identical structured paths in source order, starting at 1.
    Hash UTF-8 with LF after each owned line, preserving all other characters.
    """
    lines = source_lines(content)
    boundaries = []
    stack: list[tuple[int, str]] = []
    for index, level, title in _headings(lines):
        _push_heading(stack, level, title)
        boundaries.append((index, tuple(name for _, name in stack)))
    if not boundaries or boundaries[0][0] > 0:
        boundaries.insert(0, (0, ()))
    ends = [start for start, _ in boundaries[1:]] + [len(lines)]
    ordinals: Counter[tuple[str, ...]] = Counter()
    result = []
    for (start, path), end in zip(boundaries, ends, strict=True):
        ordinals[path] += 1
        body = section_body(lines, start + 1, end)
        anchor = hashlib.sha256((body + "\n" if start < end else "").encode())
        result.append(
            SectionInstance(
                doc_ref, path, ordinals[path], start + 1, end, anchor.hexdigest()
            )
        )
    return result


def chunks(content, limit=900):
    lines = source_lines(content)
    result, section = [], []
    pending, start = [], 0

    def flush(end):
        nonlocal pending
        if pending:
            result.append(
                {
                    "content": "\n".join(pending),
                    "section": section.copy(),
                    "start_line": start,
                    "end_line": end,
                }
            )
            pending = []

    i = 0
    while i < len(lines):
        line = lines[i]
        heading = _LEGACY_HEADING.match(line)
        if heading:
            flush(i)
            level = len(heading[1])
            section = section[: level - 1] + [heading[2]]
        fence = _FENCE.match(line)
        if fence:
            flush(i)
            j = _fence_end(lines, i, fence[1])
            closed = j < len(lines)
            close = lines[j] if closed else fence.group(1)
            end = j
            k = i + 1
            while k < end:
                begin = k
                group = [line]
                size = len(line) + len(close) + 2
                while k < end and (size + len(lines[k]) + 1 <= limit or k == begin):
                    group.append(lines[k])
                    size += len(lines[k]) + 1
                    k += 1
                start = i + 1 if begin == i + 1 else begin + 1
                pending = group + [close]
                flush(j + 1 if k == end and closed else k)
            if k == i + 1:
                start = i + 1
                pending = [line, close]
                flush(j + 1 if closed else j)
            i = j + 1 if closed else j
            continue
        if (
            not heading
            and i + 1 < len(lines)
            and "|" in line
            and re.match(r"^\s*\|?\s*:?-{3,}", lines[i + 1])
        ):
            flush(i)
            header = lines[i : i + 2]
            j = i + 2
            while (
                j < len(lines)
                and "|" in lines[j]
                and not _heading(lines[j])
                and not _FENCE.match(lines[j])
            ):
                j += 1
            k = i + 2
            while k < j:
                begin = k
                group = header.copy()
                while k < j and (
                    len("\n".join(group)) + len(lines[k]) + 1 <= limit or k == begin
                ):
                    group.append(lines[k])
                    k += 1
                start = i + 1 if begin == i + 2 else begin + 1
                pending = group
                flush(k)
            if j == i + 2:
                start = i + 1
                pending = header
                flush(j)
            i = j
            continue
        if pending and (
            not line.strip() or sum(len(x) + 1 for x in pending) + len(line) > limit
        ):
            flush(i)
        if line.strip():
            if not pending:
                start = i + 1
            pending.append(line)
        i += 1
    flush(len(lines))
    return _split_oversized(result, limit)


def _split_oversized(parts, limit):
    """Split chunks that still exceed the limit, keeping table headers."""
    result = []
    for part in parts:
        content = part["content"]
        if len(content) <= limit:
            result.append(part)
            continue
        lines = content.splitlines()
        prefix, body = [], lines
        if (
            len(lines) >= 3
            and "|" in lines[0]
            and re.match(r"^\s*\|?\s*:?-{3,}", lines[1])
        ):
            prefix, body = lines[:2], lines[2:]
        prefix_text = "\n".join(prefix)
        available = limit - len(prefix_text) - (1 if prefix else 0)
        if available <= 0:
            prefix, body = [], lines
            prefix_text = ""
            available = limit
        pieces, current = [], []

        for line in body:
            if len(line) > available:
                _flush_piece(pieces, current, prefix)
                current = []
                pieces.extend(
                    "\n".join(prefix + [line[start : start + available]])
                    if prefix
                    else line[start : start + available]
                    for start in range(0, len(line), available)
                )
                continue
            candidate = current + [line]
            text = "\n".join(prefix + candidate) if prefix else "\n".join(candidate)
            if current and len(text) > limit:
                _flush_piece(pieces, current, prefix)
                current = [line]
            else:
                current = candidate
        _flush_piece(pieces, current, prefix)
        result.extend({**part, "content": text} for text in pieces)
    return result


def _flush_piece(pieces, current, prefix):
    if current:
        pieces.append("\n".join(prefix + current) if prefix else "\n".join(current))


def section_range(lines, section):
    """Resolve the legacy title query and include its descendant headings."""
    path = []
    found = 0
    start = 0
    fence = None
    for i, line in enumerate(lines):
        marker = re.match(r"^\s*(`{3,}|~{3,})", line)
        if marker:
            token = marker.group(1)
            if fence is None:
                fence = token
            elif token[0] == fence[0] and len(token) >= len(fence):
                fence = None
            continue
        if fence:
            continue
        match = _LEGACY_HEADING.match(line)
        if not match:
            continue
        level = len(match.group(1))
        path = path[: level - 1] + [match.group(2)]
        if found and level <= found:
            return start, i
        if not found and (match.group(2) == section or " / ".join(path) == section):
            start, found = i, level
    if not found:
        raise ValueError("Section not found")
    return start, len(lines)


class MarkdownAdapter:
    id = "markdown"
    version = "1.0.0"
    display_name = "Markdown"
    project_types = ("warehouse", "document")
    parameters_schema: ClassVar[dict] = {
        "type": "object",
        "properties": {"path": {"type": "string", "default": "knowledge"}},
        "additionalProperties": False,
    }

    def read(self, directory, parameters):
        validate(parameters, self.parameters_schema)
        relative = Path(parameters.get("path", "knowledge"))
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("Markdown path must be relative to source directory")
        root = directory / relative
        if not root.exists():
            return ReadResult([], {})
        if not root.is_dir() or not root.resolve().is_relative_to(directory.resolve()):
            raise ValueError("Markdown root is not a directory within source directory")
        records, hashes = [], {}
        for category in sorted(p for p in root.iterdir() if p.is_dir()):
            docs = []
            for path in sorted(category.rglob("*.md")):
                if not path.is_file():
                    continue
                if not path.resolve().is_relative_to(directory.resolve()):
                    raise ValueError("Markdown file escapes source directory")
                raw = path.read_bytes()
                hashes[str(path.relative_to(directory))] = hashlib.sha256(
                    raw
                ).hexdigest()
                docs.append(
                    {
                        "category": category.name,
                        "path": path.relative_to(category).as_posix(),
                        "content": raw.decode("utf-8"),
                        "_source_file": path.relative_to(directory).as_posix(),
                    }
                )
            if not docs:
                continue
            if not any(d["path"] == "index.md" for d in docs):
                listing = []
                for doc in docs:
                    title = next(
                        (
                            line[2:].strip()
                            for line in doc["content"].splitlines()
                            if line.startswith("# ")
                        ),
                        doc["path"],
                    )
                    listing.append(f"- {doc['path']}：{title}")
                docs.append(
                    {
                        "category": category.name,
                        "path": "index.md",
                        "content": "# 自动生成的索引地图\n\n自动生成\n\n"
                        + "\n".join(listing),
                        "generated": True,
                        "_source_file": docs[0]["_source_file"]
                        if docs
                        else (relative / category.name / "index.md").as_posix(),
                        "_source_key": (
                            relative / category.name / "index.md"
                        ).as_posix(),
                        "_source_files": [d["_source_file"] for d in docs],
                    }
                )
            for doc in docs:
                source = doc.pop("_source_file")
                source_key = doc.pop("_source_key", None)
                source_files = tuple(doc.pop("_source_files", []))
                if doc.get("generated"):
                    hashes[source_key] = hashlib.sha256(
                        doc["content"].encode()
                    ).hexdigest()
                records.append(
                    Record("document", doc, source, source_key, source_files)
                )
        return ReadResult(records, hashes)

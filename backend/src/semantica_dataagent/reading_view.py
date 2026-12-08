"""Deterministic metadata and ordering for read-only document views."""

from collections.abc import Mapping
from hashlib import sha256
from typing import Any


def content_sha256(content: str) -> str:
    """Hash the exact UTF-8 bytes returned to a reading-view client."""
    return sha256(content.encode("utf-8")).hexdigest()


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _section_key(section: Mapping[str, Any]) -> tuple[int, int, str]:
    start = section.get("line_start")
    end = section.get("line_end")
    return (
        start if isinstance(start, int) else 0,
        end if isinstance(end, int) else 0,
        _text(section.get("ref")),
    )


def _knowledge_key(entry: Mapping[str, Any]) -> tuple[str, str, str]:
    return (
        _text(entry.get("ref")),
        _text(entry.get("id")),
        _text(entry.get("rev")),
    )


def render_document_view(view: Mapping[str, Any]) -> dict[str, Any]:
    """Return one document view with stable collection order and a content hash.

    ``content`` is the renderable product.  Its SHA-256 covers the exact text
    bytes after line-ending normalization and section slicing; response metadata
    such as timestamps or request identities never contributes to the hash.
    """
    rendered = dict(view)
    content = rendered.get("content")
    if not isinstance(content, str):
        raise TypeError("Document content must be text")
    rendered["content_sha256"] = content_sha256(content)
    if rendered.get("sections") is not None:
        rendered["sections"] = sorted(rendered["sections"], key=_section_key)
    if rendered.get("knowledge") is not None:
        rendered["knowledge"] = sorted(rendered["knowledge"], key=_knowledge_key)
    if rendered.get("knowledge_refs") is not None:
        rendered["knowledge_refs"] = sorted(
            _text(ref) for ref in rendered["knowledge_refs"]
        )
    return rendered

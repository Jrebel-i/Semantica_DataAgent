"""Persist side-by-side source claims for one semantic target key."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from sqlalchemy import select

from .db import ConflictRecord


def _fingerprint(
    target_key: str,
    doc_ref: str,
    section_ref: str | None,
    content_version: str | None,
    statement: str,
    source_quote: str,
) -> str:
    return hashlib.sha256(
        "\x00".join(
            (
                target_key,
                doc_ref,
                section_ref or "",
                content_version or "",
                statement,
                source_quote,
            )
        ).encode("utf-8")
    ).hexdigest()


def observe(
    db,
    *,
    project_id: str,
    category: str | None,
    target_key: str,
    doc_ref: str,
    section_ref: str | None,
    content_version: str | None,
    statement: str,
    source_quote: str,
) -> ConflictRecord | None:
    """Insert one claim; new evidence supersedes an adjudicated contradiction."""
    target_key = str(target_key or "").strip()
    statement = str(statement or "").strip()
    source_quote = str(source_quote or "").strip()
    if not target_key or not source_quote:
        return None
    fingerprint = _fingerprint(
        target_key, doc_ref, section_ref, content_version, statement, source_quote
    )
    existing = db.scalar(
        select(ConflictRecord).filter_by(project_id=project_id, fingerprint=fingerprint)
    )
    if existing is not None:
        return existing
    now = datetime.now(UTC)
    for prior in db.scalars(
        select(ConflictRecord).filter_by(
            project_id=project_id, target_key=target_key, status="adjudicated"
        )
    ):
        if prior.statement != statement or prior.source_quote != source_quote:
            prior.status = "superseded"
            prior.updated_at = now
    row = ConflictRecord(
        project_id=project_id,
        fingerprint=fingerprint,
        target_key=target_key,
        category=category,
        doc_ref=doc_ref,
        section_ref=section_ref,
        content_version=content_version,
        statement=statement,
        source_quote=source_quote,
        status="open",
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    return row


def list_records(
    db,
    *,
    project_id: str,
    category: str | None = None,
    status: str | None = None,
    target_key: str | None = None,
) -> list[ConflictRecord]:
    query = select(ConflictRecord).filter_by(project_id=project_id)
    if category is not None:
        query = query.where(ConflictRecord.category == category)
    if status is not None:
        query = query.where(ConflictRecord.status == status)
    if target_key is not None:
        query = query.where(ConflictRecord.target_key == target_key)
    return list(
        db.scalars(query.order_by(ConflictRecord.created_at, ConflictRecord.id))
    )


def adjudicate(
    db,
    *,
    project_id: str,
    record_id: str,
    status: str,
    reviewer_id: str,
    note: str = "",
) -> ConflictRecord | None:
    row = db.get(ConflictRecord, record_id)
    if row is None or row.project_id != project_id:
        return None
    now = datetime.now(UTC)
    if status == "adjudicated":
        for sibling in db.scalars(
            select(ConflictRecord).filter_by(
                project_id=project_id, target_key=row.target_key, status="open"
            )
        ):
            if sibling.id != row.id:
                sibling.status = "superseded"
                sibling.updated_at = now
    row.status = status
    row.adjudicated_by = reviewer_id
    row.adjudication_note = note or None
    row.updated_at = now
    return row

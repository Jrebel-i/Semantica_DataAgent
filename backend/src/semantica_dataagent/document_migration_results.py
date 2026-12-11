"""Read per-document outcomes from the migration run ledger."""

import json
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import select

from .db import DOCUMENT_MIGRATION_SOURCE, DiscoveryRun, DocumentMigrationRun

DOCUMENT_BATCH_HISTORY_LIMIT = 200

DocumentMigrationState = Literal[
    "pending", "running", "scanned", "settled", "empty", "failed", "retired"
]
DocumentOutcome = Literal["queued", "running", "succeeded", "failed", "skipped"]


def derive_migration_state(
    outcome: DocumentOutcome | None,
    obligations: list[str],
    *,
    retired: bool = False,
) -> DocumentMigrationState:
    if retired:
        return "retired"
    if outcome is None or outcome == "skipped":
        return "pending"
    if outcome in ("queued", "running"):
        return "running"
    if outcome == "failed":
        return "failed"
    if not obligations:
        return "empty"
    if all(status in ("expressed", "adjudicated") for status in obligations):
        return "settled"
    return "scanned"


@dataclass
class BatchDocuments:
    roots: set[str]
    closure: set[str]
    targets: set[str]
    failures: dict[str, dict[str, str]]

    @classmethod
    def read(cls, run: DocumentMigrationRun, task: DiscoveryRun):
        return cls(
            set(json.loads(run.roots_json)),
            set(json.loads(run.closure_json)),
            set(json.loads(task.config_snapshot).get("targets", [])),
            {item["doc_ref"]: item for item in json.loads(run.failed_json)},
        )

    def outcome(self, ref: str, status: str) -> DocumentOutcome:
        if ref not in self.targets:
            return "skipped"
        if ref in self.failures or status in ("failed", "incomplete"):
            return "failed"
        if status == "queued":
            return "queued"
        if status == "running":
            return "running"
        return "succeeded"


def run_query(project_id: str):
    return (
        select(DocumentMigrationRun, DiscoveryRun)
        .join(
            DiscoveryRun,
            (DiscoveryRun.id == DocumentMigrationRun.task_id)
            & (DiscoveryRun.project_id == DocumentMigrationRun.project_id),
        )
        .where(
            DocumentMigrationRun.project_id == project_id,
            DiscoveryRun.trigger_type == DOCUMENT_MIGRATION_SOURCE,
        )
    )


def document_batches(db, project_id: str, refs: set[str], *, full_history=False):
    """Yield matching members newest first, within the latest 200 project batches.

    Older batches do not participate in state derivation. Explicit result lookups
    can opt into full history.
    """
    query = run_query(project_id).order_by(
        DocumentMigrationRun.created_at_ns.desc(),
        DocumentMigrationRun.task_id.desc(),
    )
    if not full_history:
        query = query.limit(DOCUMENT_BATCH_HISTORY_LIMIT)
    for run, task in db.execute(query).yield_per(100):
        members = BatchDocuments.read(run, task)
        for ref in refs & (members.roots | members.closure):
            yield ref, run, task, members

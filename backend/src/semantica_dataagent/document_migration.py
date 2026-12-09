"""Document migration orchestration."""

from datetime import UTC, datetime

from .db import DiscoveryRun, sessions


def partition_documents(docs):
    accepted, skipped = [], []
    for doc in docs:
        (skipped if (doc.get("coexistence") or {}).get("entries") else accepted).append(doc["ref"])
    return accepted, skipped


def execute_task(task_id):
    with sessions().begin() as db:
        task = db.get(DiscoveryRun, task_id)
        if task is not None:
            task.status = "completed"
            task.finished_at = datetime.now(UTC)

"""Document migration orchestration."""

from datetime import UTC, datetime
import posixpath
import re

from . import document_api, knowledge, knowledge_synthesizer
from .markdown import doc_ref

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
            task.status = "failed"
            task.error = "Document migration execution is not available: candidate-generation write isolation has not been established"
            task.finished_at = datetime.now(UTC)


def resolve_closure(refs, project_id):
    """Read visible linked documents in breadth-first order, up to five hops."""
    from collections import deque
    from pathlib import PurePosixPath
    from urllib.parse import unquote, urlsplit

    queue = deque((ref, 0) for ref in dict.fromkeys(refs))
    seen = set()
    docs = []
    truncated = False
    while queue:
        ref, depth = queue.popleft()
        if ref in seen:
            continue
        seen.add(ref)
        if len(seen) > 50:
            raise ValueError("Document closure exceeds 50 documents")
        doc = document_api.read_document(ref, project_id=project_id)
        docs.append(doc)
        links = re.findall(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]|(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+[^)]*)?\)", doc.get("content", ""))
        for wiki, markdown in links:
            target = unquote((wiki or markdown).strip().split("#", 1)[0])
            if not target or urlsplit(target).scheme not in ("", "document"):
                continue
            if target.startswith("document:"):
                linked = target
            else:
                if not target.endswith(".md"):
                    continue
                path = posixpath.normpath(posixpath.join(str(PurePosixPath(doc["path"]).parent), target))
                if path == ".." or path.startswith("../") or path.startswith("/"):
                    continue
                linked = doc_ref(doc["category"], path)
            if linked not in seen:
                if depth >= 5:
                    truncated = True
                else:
                    queue.append((linked, depth + 1))
    return docs, truncated


def associate_catalog(docs, project_id):
    """Select pointer-generation tables whose names or fields occur in the text."""
    tokens = knowledge_synthesizer._tokens("\n".join(d.get("content", "") for d in docs))
    tables = knowledge.describe(summary=False, project_id=project_id)
    return [table for table in tables if str(table.get("name", "")).lower() in tokens or any(str(field.get("name", "")).lower() in tokens for field in table.get("fields", []))]


def select_candidate(pointer, generations):
    candidates = [generation for generation in generations if generation != pointer]
    if len(candidates) != 1:
        raise ValueError("Exactly one isolated candidate generation is required")
    return candidates[0]

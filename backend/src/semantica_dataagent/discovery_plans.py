"""SQLite audit records for document reconciliation."""

import hashlib
import json

from sqlalchemy.dialects.sqlite import insert

from .db import DiscoveryPlan, DiscoveryPlanDecision, sessions


def identity(*parts: object) -> str:
    encoded = json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def ensure_plan(
    project_id: str, generation: str, event_id: str, document_ref: str
) -> str:
    plan_id = identity(project_id, generation, event_id, document_ref)
    with sessions()() as db, db.begin():
        db.execute(
            insert(DiscoveryPlan)
            .values(
                id=plan_id,
                project_id=project_id,
                generation=generation,
                event_id=event_id,
                document_ref=document_ref,
            )
            .on_conflict_do_nothing()
        )
    return plan_id


def record_decision(plan_id: str, decision_id: str, report: dict) -> None:
    with sessions()() as db, db.begin():
        db.execute(
            insert(DiscoveryPlanDecision)
            .values(plan_id=plan_id, id=decision_id, gate_report=report)
            .on_conflict_do_nothing()
        )

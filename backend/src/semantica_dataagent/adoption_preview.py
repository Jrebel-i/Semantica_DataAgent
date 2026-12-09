"""Read-only retrieval comparisons for migration adoption."""

from dataclasses import replace
from typing import Literal

from pydantic import BaseModel

from . import knowledge, project_context
from .eval import DEFAULT_CATEGORY
from .eval_questions import _read_raw_rows
from .migration_category_state import ReadDecision
from .storage_errors import StorageUnavailable


class PreviewHit(BaseModel):
    ref: str
    type: str
    name: str | None = None
    path: str | None = None
    section: str | None = None
    score: float
    sources: list[Literal["exact", "fulltext", "vector", "graph", "alias"]]


class QuestionComparison(BaseModel):
    question: str
    category: str
    source: Literal["confirmed", "document_sample"]
    current: list[PreviewHit]
    proposed: list[PreviewHit]


class AdoptionPreview(BaseModel):
    generation: str
    category: str
    target_questions: list[QuestionComparison]
    non_target_questions: list[QuestionComparison]
    review_note: Literal["未经业务审定"] | None
    sampling_note: str | None


def _document_questions(project, category, *, target, hidden, used, limit):
    # Sample the built source chunks so edits on disk cannot leak into G.
    values = project.values
    rows = knowledge.execute(
        knowledge.read_graph(values, require_readable=True),
        """
        MATCH (n:SDAChunk {generation:$generation})
        WHERE NOT coalesce(n.generated, false)
          AND (($target AND n.category = $category) OR
               (NOT $target AND n.category <> '' AND NOT n.category IN $hidden))
        WITH coalesce(n.category, '') AS category,
             CASE WHEN trim(coalesce(n.section, '')) <> '' THEN left(trim(n.section), 160)
                  ELSE left(trim(n.content), 160) END AS topic
        WHERE topic <> '' AND NOT toLower(topic) IN $used
        WITH toLower(topic) AS key, min(category) AS category, min(topic) AS topic
        RETURN category, topic ORDER BY category, key LIMIT $limit
        """,
        {
            "generation": project.generation,
            "target": target,
            "category": category,
            "hidden": sorted(hidden),
            "used": sorted(used),
            "limit": limit,
        },
    )
    return [(row["topic"], row["category"], "document_sample") for row in rows]


def compare(
    project: project_context.ProjectContext, category: str, current: ReadDecision
) -> AdoptionPreview:
    proposed = replace(
        current, hidden_categories=current.hidden_categories | {category}
    )
    try:
        _, rows = _read_raw_rows(project.project_id)
    except (OSError, ValueError, TypeError) as exc:
        raise StorageUnavailable(
            "Project evaluation questions are unavailable"
        ) from exc
    targets = {}
    controls = {}
    for row in rows:
        if row.get("answer_confirmed") is not True:
            continue
        question = row.get("question")
        if not isinstance(question, str) or not question.strip():
            raise StorageUnavailable("Project evaluation questions are unavailable")
        question = question.strip()
        question_category = (
            str(row.get("category") or DEFAULT_CATEGORY).strip() or DEFAULT_CATEGORY
        )
        questions = targets if question_category == category else controls
        questions.setdefault(
            question.lower(), (question, question_category, "confirmed")
        )

    target_questions = list(targets.values())
    if not target_questions:
        target_questions = _document_questions(
            project,
            category,
            target=True,
            hidden=proposed.hidden_categories,
            used=set(),
            limit=5,
        )
    used = {question.lower() for question, *_ in target_questions}
    non_target_questions = [item for key, item in controls.items() if key not in used][
        :5
    ]
    if len(non_target_questions) < 3:
        used.update(question.lower() for question, *_ in non_target_questions)
        non_target_questions += _document_questions(
            project,
            category,
            target=False,
            hidden=proposed.hidden_categories,
            used=used,
            limit=3 - len(non_target_questions),
        )

    def comparison(item):
        question, question_category, source = item
        return QuestionComparison(
            question=question,
            category=question_category,
            source=source,
            current=[
                PreviewHit.model_validate(hit)
                for hit in knowledge._search_with_policy(
                    question, "all", 5, project=project, decision=current
                ).hits
            ],
            proposed=[
                PreviewHit.model_validate(hit)
                for hit in knowledge._search_with_policy(
                    question, "all", 5, project=project, decision=proposed
                ).hits
            ],
        )

    notes = []
    if not target_questions:
        notes.append("该分类无可抽样的源文档")
    if len(non_target_questions) < 3:
        notes.append("可用的非目标问题不足 3 道")
    return AdoptionPreview(
        generation=project.generation,
        category=category,
        target_questions=[comparison(item) for item in target_questions],
        non_target_questions=[comparison(item) for item in non_target_questions],
        review_note=None if targets else "未经业务审定",
        sampling_note="；".join(notes) or None,
    )

"""Evidence-backed clarification requests for online and local MCP callers."""

import json
import uuid
from typing import Annotated

from pydantic import BaseModel, Field, WithJsonSchema

from . import knowledge
from .db import Clarification, Conversation, TurnEvent, sessions
from .mcp_context import (
    current_conversation_id,
    current_requester,
    evaluation_read_only,
)


class ClarificationOption(BaseModel):
    label: str = Field(min_length=1, max_length=500, pattern=r"\S")
    ref: str = Field(min_length=1, max_length=2000, pattern=r"\S")


class ClarificationQuestion(BaseModel):
    question: str = Field(min_length=1, max_length=2000, pattern=r"\S")
    options: list[ClarificationOption] = Field(min_length=2, max_length=5)


class ClarificationAnswerChoice(BaseModel):
    question_id: str = Field(min_length=1, max_length=4000)
    option_id: str = Field(min_length=1, max_length=4000)


class ConceptSelection(BaseModel):
    id: str = Field(min_length=1, max_length=20000)
    label: str = Field(min_length=1, max_length=20000)
    ref: str = Field(min_length=1, max_length=20000)
    question: str = Field(min_length=1, max_length=20000)


def clarification_option_ids(questions: object) -> dict[str, set[str]]:
    """Read the usable identifiers from persisted clarification questions."""
    ids: dict[str, set[str]] = {}
    if not isinstance(questions, list):
        return ids
    for question in questions:
        if not isinstance(question, dict) or not isinstance(question.get("id"), str):
            continue
        options = question.get("options")
        if isinstance(options, list):
            ids[question["id"]] = {
                option["id"]
                for option in options
                if isinstance(option, dict) and isinstance(option.get("id"), str)
            }
    return ids


def record_concept_selection(
    db, conversation: Conversation, turn_id: int, selection: ConceptSelection
) -> tuple[TurnEvent, TurnEvent]:
    """A search selection starts its conversation already answered."""
    option = selection.model_dump(exclude={"question"})
    question_id = uuid.uuid4().hex
    questions = [
        {
            "id": question_id,
            "question": selection.question,
            "options": [option],
        }
    ]
    clarification_id = uuid.uuid4().hex
    db.add(
        Clarification(
            id=clarification_id,
            owner_id=conversation.owner_id,
            conversation_id=conversation.id,
            questions=json.dumps(questions, ensure_ascii=False),
            status="answered",
        )
    )
    return (
        TurnEvent(
            turn_id=turn_id,
            seq=0,
            type="clarification",
            data=json.dumps({"questions": questions}, ensure_ascii=False),
        ),
        clarification_answered_event(
            turn_id,
            1,
            clarification_id,
            [
                ClarificationAnswerChoice(
                    question_id=question_id, option_id=selection.id
                )
            ],
        ),
    )


def clarification_answered_event(
    turn_id: int,
    seq: int,
    clarification_id: str,
    choices: list[ClarificationAnswerChoice],
) -> TurnEvent:
    return TurnEvent(
        turn_id=turn_id,
        seq=seq,
        type="clarification_answered",
        data=json.dumps(
            {
                "clarification_id": clarification_id,
                "choices": [choice.model_dump() for choice in choices],
            },
            ensure_ascii=False,
        ),
    )


def _inline_question_schema() -> dict:
    # Some MCP clients rebuild the root schema without copying its $defs.
    schema = ClarificationQuestion.model_json_schema()
    definitions = schema.pop("$defs", {})

    def inline(value):
        if isinstance(value, list):
            return [inline(item) for item in value]
        if isinstance(value, dict):
            if "$ref" in value:
                name = value["$ref"].removeprefix("#/$defs/")
                return inline(definitions[name])
            return {key: inline(item) for key, item in value.items()}
        return value

    return inline(schema)


Questions = Annotated[
    list[ClarificationQuestion],
    Field(min_length=1, max_length=3),
    WithJsonSchema(
        {
            "type": "array",
            "minItems": 1,
            "maxItems": 3,
            "items": _inline_question_schema(),
        }
    ),
]


def _question(value) -> ClarificationQuestion:
    if isinstance(value, ClarificationQuestion):
        return value
    return ClarificationQuestion.model_validate(value)


def _owned_conversation(conversation_id: str, owner_id: str) -> None:
    with sessions()() as db:
        row = db.get(Conversation, conversation_id)
    if row is None or row.owner_id != owner_id:
        raise ValueError("Conversation not found")


def request_clarification(questions: Questions, project_id: str | None = None) -> dict:
    """Ask the questioner to pick an evidence-backed interpretation.

    A clarification never changes retrieval or answer rules.  The caller's
    next message is an ordinary turn in the same conversation, so a choice only
    applies to the question being answered.
    """
    requester = current_requester()
    conversation_id = current_conversation_id()
    if conversation_id is not None:
        _owned_conversation(conversation_id, requester.id)

    normalized = [_question(item) for item in questions]
    if not 1 <= len(normalized) <= 3:
        raise ValueError("Clarification requires 1 to 3 questions")
    refs = [option.ref for question in normalized for option in question.options]
    if not refs:
        raise ValueError("Clarification requires evidence references")
    if project_id in (None, "default"):
        existing = knowledge.existing_refs(refs)
    else:
        existing = knowledge.existing_refs(refs, project_id)
    missing = sorted(set(refs) - existing)
    if missing:
        raise ValueError(
            "Evidence reference is not in the current knowledge generation: "
            + ", ".join(missing)
        )

    rendered = []
    for question in normalized:
        rendered.append(
            {
                "id": uuid.uuid4().hex,
                "question": question.question,
                "options": [
                    {
                        "id": uuid.uuid4().hex,
                        "label": option.label,
                        "ref": option.ref,
                    }
                    for option in question.options
                ],
            }
        )

    clarification_id = uuid.uuid4().hex
    if not evaluation_read_only():
        row = Clarification(
            id=clarification_id,
            owner_id=requester.id,
            conversation_id=conversation_id,
            questions=json.dumps(rendered, ensure_ascii=False),
            status="pending",
        )
        with sessions().begin() as db:
            db.add(row)
    return {
        "clarification_id": clarification_id,
        "conversation_id": conversation_id,
        "status": "pending",
        "questions": rendered,
    }

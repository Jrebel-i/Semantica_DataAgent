"""Private credentials attached to the authenticated caller."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from .auth import Requester, current_requester
from .crypto import decrypt, encrypt
from .db import PersonalDtbToken, PersonalLlmKey, sessions

router = APIRouter()


class DtbTokenInput(BaseModel):
    token: str = Field(max_length=8192)


class DtbTokenStatus(BaseModel):
    configured: bool


@router.get("/api/v1/me/dtb-token", response_model=DtbTokenStatus)
def token_status(user: Annotated[Requester, Depends(current_requester)]):
    with sessions()() as db:
        return DtbTokenStatus(configured=db.get(PersonalDtbToken, user.id) is not None)


@router.put("/api/v1/me/dtb-token", response_model=DtbTokenStatus)
def save_token(
    body: DtbTokenInput, user: Annotated[Requester, Depends(current_requester)]
):
    with sessions().begin() as db:
        row = db.get(PersonalDtbToken, user.id)
        if not body.token:
            if row is not None:
                db.delete(row)
        elif row is None:
            db.add(
                PersonalDtbToken(owner_id=user.id, encrypted_token=encrypt(body.token))
            )
        else:
            row.encrypted_token = encrypt(body.token)
    return DtbTokenStatus(configured=bool(body.token))


class LlmKeyInput(BaseModel):
    model_config = {"extra": "forbid"}

    api_key: str = Field(max_length=8192)


class LlmKeyStatus(BaseModel):
    configured: bool


class PersonalLlmKeyMissingError(ValueError):
    """Raised when an online user ask is attempted without a bound personal LLM SK."""


def decrypt_user_llm_key(db, user_id: str) -> str | None:
    """Return the user's decrypted personal LLM SK if configured, else None."""
    row = db.get(PersonalLlmKey, user_id)
    if row is None or not row.encrypted_key:
        return None
    return decrypt(row.encrypted_key)


def resolve_user_llm_key(db, user_id: str) -> str:
    """Return the user's personal LLM SK or raise PersonalLlmKeyMissingError."""
    secret = decrypt_user_llm_key(db, user_id)
    if not secret:
        raise PersonalLlmKeyMissingError(
            "请先在「个人设置」中绑定个人大模型 SK 后再发起问数"
        )
    return secret


@router.get("/api/v1/me/llm-key", response_model=LlmKeyStatus)
def llm_key_status(user: Annotated[Requester, Depends(current_requester)]):
    with sessions()() as db:
        return LlmKeyStatus(configured=db.get(PersonalLlmKey, user.id) is not None)


@router.put("/api/v1/me/llm-key", response_model=LlmKeyStatus)
def save_llm_key(
    body: LlmKeyInput, user: Annotated[Requester, Depends(current_requester)]
):
    cleaned = body.api_key.strip()
    now = datetime.now(UTC)
    with sessions().begin() as db:
        row = db.get(PersonalLlmKey, user.id)
        if not cleaned:
            if row is not None:
                db.delete(row)
        elif row is None:
            db.add(
                PersonalLlmKey(
                    owner_id=user.id,
                    encrypted_key=encrypt(cleaned),
                    updated_at=now,
                )
            )
        else:
            row.encrypted_key = encrypt(cleaned)
            row.updated_at = now
    return LlmKeyStatus(configured=bool(cleaned))

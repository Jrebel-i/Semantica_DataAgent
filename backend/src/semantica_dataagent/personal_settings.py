"""Private credentials attached to the authenticated caller."""

import re
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field

from .auth import Requester, current_requester
from .crypto import decrypt, encrypt
from .db import PersonalDtbToken, PersonalEnvVar, PersonalLlmKey, sessions
from .skill_catalog import is_reserved_secret_name

router = APIRouter()


def _mask_secret(secret: str | None) -> str | None:
    """Return a safe prefix/suffix masked preview without exposing the full secret."""
    if not secret:
        return None
    cleaned = secret.strip()
    if not cleaned:
        return None
    if len(cleaned) <= 4:
        return "****"
    if len(cleaned) <= 8:
        return f"{cleaned[:2]}****{cleaned[-2:]}"
    return f"{cleaned[:4]}****{cleaned[-4:]}"


class DtbTokenInput(BaseModel):
    token: str = Field(max_length=8192)


class DtbTokenStatus(BaseModel):
    configured: bool
    masked_preview: str | None = None


# 路径 /api/v1/me/dtb-token 命名历史遗留，实际语义是「个人 AI Gov Dev Key」（配合 Gov 网关 X-Agent-Key）。
@router.get("/api/v1/me/dtb-token", response_model=DtbTokenStatus)
def token_status(user: Annotated[Requester, Depends(current_requester)]):
    with sessions()() as db:
        row = db.get(PersonalDtbToken, user.id)
        if row is None or not row.encrypted_token:
            return DtbTokenStatus(configured=False, masked_preview=None)
        return DtbTokenStatus(
            configured=True,
            masked_preview=_mask_secret(decrypt(row.encrypted_token)),
        )


# 路径 /api/v1/me/dtb-token 命名历史遗留，实际语义是「个人 AI Gov Dev Key」（配合 Gov 网关 X-Agent-Key）。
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
    return DtbTokenStatus(
        configured=bool(body.token),
        masked_preview=_mask_secret(body.token),
    )


class LlmKeyInput(BaseModel):
    model_config = {"extra": "forbid"}

    api_key: str = Field(max_length=8192)


class LlmKeyStatus(BaseModel):
    configured: bool
    masked_preview: str | None = None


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
        secret = decrypt_user_llm_key(db, user.id)
        return LlmKeyStatus(
            configured=secret is not None,
            masked_preview=_mask_secret(secret),
        )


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
    return LlmKeyStatus(
        configured=bool(cleaned),
        masked_preview=_mask_secret(cleaned),
    )


_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_MAX_PERSONAL_ENV_VARS = 100


class PersonalEnvVarInput(BaseModel):
    model_config = {"extra": "forbid"}

    value: str = Field(min_length=1, max_length=8192)


class PersonalEnvVarView(BaseModel):
    name: str
    masked_preview: str | None = None
    updated_at: datetime | None = None


def _validate_env_var_name(name: str) -> str:
    cleaned = name.strip()
    if not _ENV_VAR_NAME_RE.fullmatch(cleaned):
        raise HTTPException(
            422,
            "环境变量名格式不合法：需以字母或下划线开头，仅包含字母、数字、下划线（最长 64 字符）",
        )
    if is_reserved_secret_name(cleaned) or is_reserved_secret_name(cleaned.upper()):
        raise HTTPException(
            422, f"环境变量名 {cleaned} 为系统保留字段，禁止覆盖"
        )
    return cleaned


def decrypt_user_env_vars(db, user_id: str) -> dict[str, str]:
    """Return all valid decrypted personal env vars for the user."""
    rows = (
        db.query(PersonalEnvVar)
        .filter_by(owner_id=user_id)
        .order_by(PersonalEnvVar.var_name.asc())
        .all()
    )
    result: dict[str, str] = {}
    for row in rows:
        if (
            not row.var_name
            or not row.encrypted_value
            or is_reserved_secret_name(row.var_name)
            or is_reserved_secret_name(row.var_name.upper())
        ):
            continue
        val = decrypt(row.encrypted_value)
        if val:
            result[row.var_name] = val
    return result


@router.get("/api/v1/me/env-vars", response_model=list[PersonalEnvVarView])
def list_env_vars(user: Annotated[Requester, Depends(current_requester)]):
    with sessions()() as db:
        rows = (
            db.query(PersonalEnvVar)
            .filter_by(owner_id=user.id)
            .order_by(PersonalEnvVar.var_name.asc())
            .all()
        )
        return [
            PersonalEnvVarView(
                name=row.var_name,
                masked_preview=_mask_secret(decrypt(row.encrypted_value)),
                updated_at=row.updated_at,
            )
            for row in rows
        ]


@router.put("/api/v1/me/env-vars/{name}", response_model=PersonalEnvVarView)
def upsert_env_var(
    name: str,
    body: PersonalEnvVarInput,
    user: Annotated[Requester, Depends(current_requester)],
):
    cleaned_name = _validate_env_var_name(name)
    cleaned_value = body.value.strip()
    if not cleaned_value:
        raise HTTPException(422, "环境变量值不能为空")
    now = datetime.now(UTC)
    with sessions().begin() as db:
        row = db.get(PersonalEnvVar, (user.id, cleaned_name))
        if row is None:
            count = db.query(PersonalEnvVar).filter_by(owner_id=user.id).count()
            if count >= _MAX_PERSONAL_ENV_VARS:
                raise HTTPException(
                    422, f"个人环境变量最多支持 {_MAX_PERSONAL_ENV_VARS} 个"
                )
            db.add(
                PersonalEnvVar(
                    owner_id=user.id,
                    var_name=cleaned_name,
                    encrypted_value=encrypt(cleaned_value),
                    updated_at=now,
                )
            )
        else:
            row.encrypted_value = encrypt(cleaned_value)
            row.updated_at = now
    return PersonalEnvVarView(
        name=cleaned_name,
        masked_preview=_mask_secret(cleaned_value),
        updated_at=now,
    )


@router.delete("/api/v1/me/env-vars/{name}", status_code=204)
def delete_env_var(
    name: str,
    user: Annotated[Requester, Depends(current_requester)],
):
    cleaned_name = name.strip()
    with sessions().begin() as db:
        row = db.get(PersonalEnvVar, (user.id, cleaned_name))
        if row is not None:
            db.delete(row)
    return Response(status_code=204)

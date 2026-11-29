"""Shared validation for structured query-history filters."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AfterValidator, Field, TypeAdapter, ValidationError
from typing_extensions import TypeAliasType


class DiscoveryFilterConfigError(ValueError):
    """A history filter configuration cannot be safely used."""


def _validate_column(column: str) -> str:
    from .project_context import is_valid_sql_identifier

    if not is_valid_sql_identifier(column):
        raise ValueError("过滤列名不合法")
    return column


def _validate_text(value: str) -> str:
    if not value.isprintable() and value != "":
        raise ValueError("过滤值包含不可打印字符")
    return value


def _validate_source(value: str) -> str:
    if not value.strip():
        raise ValueError("排除来源不能为空白")
    return _validate_text(value)


Column = Annotated[
    str, Field(strict=True, max_length=128), AfterValidator(_validate_column)
]
FilterLiteral = TypeAliasType(
    "FilterLiteral",
    Annotated[str, Field(strict=True, max_length=256), AfterValidator(_validate_text)]
    | Annotated[int, Field(strict=True, ge=-(2**53 - 1), le=2**53 - 1)],
)
ExtraFilters = TypeAliasType(
    "ExtraFilters",
    Annotated[
        list[
            tuple[Column, Literal["=", "!="], FilterLiteral]
            | tuple[
                Column,
                Literal["IN"],
                Annotated[
                    list[FilterLiteral], Field(strict=True, min_length=1, max_length=20)
                ],
            ]
            | tuple[Column, Literal["IS NULL", "IS NOT NULL"], None]
        ],
        Field(strict=True, max_length=20),
    ],
)
ExcludeSources = TypeAliasType(
    "ExcludeSources",
    Annotated[
        list[
            Annotated[
                str,
                Field(strict=True, max_length=256),
                AfterValidator(_validate_source),
            ]
        ],
        Field(strict=True, max_length=20),
    ],
)
_FILTER_ADAPTERS = {
    "extra_filters": TypeAdapter(ExtraFilters),
    "exclude_sources": TypeAdapter(ExcludeSources),
}


def validate_discovery_filter(field: str, value: object, *, stored: bool = False):
    adapter = _FILTER_ADAPTERS[field]
    try:
        if stored:
            return adapter.validate_json(value)
        return adapter.validate_python(value)
    except ValidationError:
        raise DiscoveryFilterConfigError(
            f"{field} 配置无效，请重新保存发现配置"
        ) from None


def validate_exclude_sources_caller(
    exclude_sources: list[str], caller_column: str | None
):
    if exclude_sources and not caller_column:
        raise DiscoveryFilterConfigError("exclude_sources 需要配置调用方列")

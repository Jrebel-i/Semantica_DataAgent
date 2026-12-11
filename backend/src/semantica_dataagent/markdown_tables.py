"""Read explicit Markdown table facts without inferring physical identifiers."""

import re
from collections.abc import Iterator
from dataclasses import dataclass

from .markdown import _FENCE, _fence_end, _heading, source_lines
from .semantic_overrides import legacy_target_to_patch

FIELD = ("字段名", "字段", "列名", "column", "column name", "field", "field name")
TABLE = ("表名", "table", "table name", "物理表")
TYPE = ("类型", "数据类型", "type", "data type")
COMMENT = ("说明", "描述", "备注", "含义", "comment", "description")
METRIC = ("指标名", "指标名称", "指标", "metric", "metric name", "kpi")
FORMULA = ("公式", "计算公式", "表达式", "formula", "expression")
CALIBER = ("口径", "统计口径", "caliber")
_SLUG = re.compile(r"[a-z][a-z0-9_-]*")
_IDENT = r"[A-Za-z_][A-Za-z0-9_]*"
_QUALIFIED = re.compile(rf"{_IDENT}(?:\.{_IDENT}){{1,2}}")
_DELIMITER = re.compile(r":?-+:?")


@dataclass(frozen=True)
class TableRow:
    heading: str
    cells: dict[str, str]
    quote: str


@dataclass(frozen=True)
class TableFact:
    target: str
    patch: dict
    quote: str


def _cells(line: str) -> list[str]:
    if line.startswith(("    ", "\t")):
        return []
    parts = []
    current = []
    escaped = False
    for char in line.strip():
        if escaped:
            current.extend((char,) if char == "|" else ("\\", char))
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == "|":
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(char)
    if not parts:
        return []
    if escaped:
        current.append("\\")
    parts.append("".join(current).strip())
    if line.lstrip().startswith("|"):
        parts.pop(0)
    if parts and not parts[-1] and line.rstrip().endswith("|"):
        parts.pop()
    return parts


def outside_fences(lines: list[str]) -> Iterator[tuple[int, str]]:
    index = 0
    while index < len(lines):
        line = lines[index]
        if fence := _FENCE.match(line):
            yield index, ""
            index = _fence_end(lines, index, fence[1]) + 1
        else:
            yield index, line
            index += 1


def cell(cells: dict[str, str], names: tuple[str, ...]) -> str:
    matches = [cells[name] for name in names if name in cells]
    return matches[0] if len(matches) == 1 else ""


def literal(value: str) -> str:
    return value[1:-1] if re.fullmatch(r"`[^`]+`", value) else value


def table_rows(content: str, heading: str = "") -> Iterator[TableRow]:
    headers: list[str] = []
    previous = ""
    for _, line in outside_fences(source_lines(content)):
        if title := _heading(line):
            heading = title[1]
        cells = _cells(line)
        if cells and all(_DELIMITER.fullmatch(value) for value in cells):
            names = [literal(name).casefold() for name in _cells(previous)]
            headers = (
                names
                if len(names) == len(cells) == len(set(names)) and all(names)
                else []
            )
        elif headers and cells:
            if len(cells) == len(headers):
                yield TableRow(heading, dict(zip(headers, cells, strict=True)), line)
        else:
            headers = []
        previous = line


def dictionary_candidates(content: str, section: str = "") -> Iterator[TableFact]:
    heading = section.rsplit(" / ", 1)[-1]
    for row in table_rows(content, heading):
        field = literal(cell(row.cells, FIELD))
        table = literal(cell(row.cells, TABLE))
        comment = cell(row.cells, COMMENT)
        if not comment:
            continue
        if any(name in row.cells for name in FIELD):
            if not any(name in row.cells for name in TABLE):
                table = literal(row.heading)
            if not (_QUALIFIED.fullmatch(table) and re.fullmatch(_IDENT, field)):
                continue
            target = f"field:{table}.{field}"
        elif _QUALIFIED.fullmatch(table):
            target = f"table:{table}"
        else:
            continue
        if patch := legacy_target_to_patch(target, comment):
            yield TableFact(target, patch, row.quote)


@dataclass(frozen=True)
class MetricRow:
    quote: str
    slug: str
    entry: dict[str, str]
    description: str

    @property
    def can_submit(self) -> bool:
        return bool(
            _SLUG.fullmatch(self.slug)
            and _QUALIFIED.fullmatch(self.entry["table"])
            and _SLUG.fullmatch(self.entry["concept_ref"])
            and self.entry["dialect"] in {"hive", "spark", "doris"}
        )


def metric_rows(content: str) -> Iterator[MetricRow]:
    for row in table_rows(content):
        name = literal(cell(row.cells, METRIC))
        formula = literal(cell(row.cells, FORMULA))
        if not name or not formula:
            continue
        yield MetricRow(
            row.quote,
            literal(cell(row.cells, ("slug", "指标编码"))) or name,
            {
                "name": name,
                "expression": formula,
                "table": literal(cell(row.cells, TABLE)),
                "dialect": literal(cell(row.cells, ("dialect", "方言"))),
                "concept_ref": literal(cell(row.cells, ("concept_ref", "概念引用"))),
                **(
                    {"description": caliber}
                    if (caliber := cell(row.cells, CALIBER))
                    else {}
                ),
            },
            cell(row.cells, COMMENT),
        )

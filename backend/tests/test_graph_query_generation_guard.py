"""守护所有发往 Neo4j 的 Cypher 查询都限定在单个 generation 内 (#357)。

测试只做静态审计，不导入或执行运行时模块：从 ``backend/src/semantica_dataagent``
的 AST 里提取每条 Cypher 文本，按 ``UNION`` 拆成分支，并对每个 ``OPTIONAL MATCH``
和每个 ``CALL { ... }`` 子查询的分支单独断言 generation 条件。

允许两类豁免：

* ``WHITELIST``：确实与代无关的查询（索引 DDL、等待索引、按代参数删除等）。
* ``KNOWN_GAPS``：当前代码里已经存在的缺口。本票只登记、不修复，由协调者另开
  缺陷票。修复后对应条目会变成“过期”，测试会要求把它从列表里删掉。
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src" / "semantica_dataagent"

# 只把真正的 Cypher 结构当成查询，避免把条件判断里的片段（例如
# ``"UNWIND $rows AS row"``）或拼接片段（例如 ``"MATCH p="``）误判为查询。
_CYPHER = re.compile(
    r"(MATCH\s*\(|MERGE\s*\(|CREATE\s*(?:\(|INDEX|FULLTEXT)"
    r"|CALL\s*(?:db\.|\{)|\$batch_size)",
    re.IGNORECASE,
)

# 四种等价写法：节点/关系属性、WHERE 等值、STARTS WITH、IN。
_GENERATION = (
    re.compile(r"\{\s*generation\s*:", re.IGNORECASE),
    re.compile(r"\b[\w`]+\.generation\s*=", re.IGNORECASE),
    re.compile(r"\b[\w`]+\.generation\s+STARTS\s+WITH\b", re.IGNORECASE),
    re.compile(r"\b[\w`]+\.generation\s+IN\b", re.IGNORECASE),
)

_CLAUSE = re.compile(
    r"\b(WITH|RETURN|OPTIONAL\s+MATCH|MATCH|UNION|CALL|SET|DELETE|CREATE|MERGE)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Violation:
    """一条未被 generation 限定的查询分支。"""

    query_id: str
    kind: str
    text: str

    @property
    def normalized(self) -> str:
        return _normalize(self.text)


@dataclass(frozen=True)
class Exemption:
    """白名单项：用稳定的 Cypher 片段标识查询，并写明豁免理由。"""

    query: str
    reason: str
    projection_only: bool = False


WHITELIST = (
    Exemption(
        query="CREATE INDEX",
        reason=(
            "索引 DDL：knowledge.ensure_build_indexes 创建按代查询用的范围索引，"
            "不读取代数据，语句本身不需要 generation 参数。"
        ),
    ),
    Exemption(
        query="CREATE FULLTEXT INDEX",
        reason=(
            "全文索引 DDL：table_stage/dimension_stage 创建跨代共享的全文索引，"
            "按固定索引名幂等执行，不读取代数据。"
        ),
    ),
    Exemption(
        query="CALL db.awaitIndex",
        reason=(
            "索引就绪等待：CALL db.awaitIndexes / db.awaitIndex 只等待索引建好，"
            "不读取任何节点或关系。"
        ),
    ),
    Exemption(
        query="MATCH (route:SDAKnowledgeIndex {name:$knowledge_v2})",
        reason="全文索引读指针按索引名全局共享，与知识代无关。",
    ),
    Exemption(
        query="MATCH (route:SDAKnowledgeIndex {name:$knowledge_v3}) REMOVE route.drain_pending",
        reason="共享全文索引切读后的排空标记，与知识代无关。",
    ),
    Exemption(
        query="MERGE (route:SDAKnowledgeIndex {name:$index})",
        reason="全文索引升级发布全局读指针，与知识代无关。",
    ),
    Exemption(
        query=(
            "WITH seed RETURN null AS item, null AS concept_ref, null AS concept_name, "
            "null AS mapping_description, null AS mapping_condition, "
            "null AS mapping_is_primary, null AS target_ref, null AS table_ref, "
            "null AS mapping_target, 'none' AS row_kind, true AS visible"
        ),
        reason=(
            "搜索图扩展的空占位分支只投影常量（#582 起含 mapping_target 空列），"
            "seed 已在外层 MATCH 按代限定。"
        ),
        projection_only=True,
    ),
    Exemption(
        query="$batch_size",
        reason=(
            "delete_batches 模板：代条件由调用方传入的 match_query 提供；"
            "knowledge/task_stage/relationships 的所有调用点都已被同一测试审计，"
            "match_query 均带 generation 条件。"
        ),
    ),
)

KNOWN_GAPS = ()


def _normalize(text: str) -> str:
    return " ".join(text.split())


def _has_generation(text: str) -> bool:
    return any(pattern.search(text) for pattern in _GENERATION)


def _render(node: ast.AST, constants: dict[str, str]) -> str | None:
    """尽力把字符串表达式还原成 Cypher 文本，动态部分用 ``{}`` 占位。"""

    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            if isinstance(value, ast.Constant):
                parts.append(str(value.value))
            elif value.conversion == -1 and value.format_spec is None:
                rendered = _render(value.value, constants)
                parts.append(rendered if rendered is not None else "{}")
            else:
                parts.append("{}")
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
        left = _render(node.left, constants)
        if isinstance(node.op, ast.Mod):
            template = left if left is not None else "{}"
            return re.sub(r"%[sd]", "{}", template)
        right = _render(node.right, constants)
        return (left if left is not None else "{}") + (
            right if right is not None else "{}"
        )
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "replace"
    ):
        return _render(node.func.value, constants)
    return None


def _module_constants(tree: ast.Module) -> dict[str, str]:
    """解析模块按顺序定义的 Cypher 字符串常量。"""

    constants = {}
    for statement in tree.body:
        if not isinstance(statement, ast.Assign) or len(statement.targets) != 1:
            continue
        target = statement.targets[0]
        if isinstance(target, ast.Name) and target.id.isupper():
            rendered = _render(statement.value, constants)
            if rendered is not None:
                constants[target.id] = rendered
            else:
                constants.pop(target.id, None)
    return constants


def _walk_queries(node: ast.AST, constants: dict[str, str], func: str = "<module>"):
    """遍历 AST，产出 ``(函数名, 行号, Cypher 文本)``，不重复下探已提取的字符串。"""

    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for child in ast.iter_child_nodes(node):
            yield from _walk_queries(child, constants, node.name)
        return
    if isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp)) or (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "replace"
    ):
        text = _render(node, constants)
        if text is not None and _CYPHER.search(text):
            yield func, getattr(node, "lineno", 0), text
            return
    for child in ast.iter_child_nodes(node):
        # Membership checks can use Cypher text as a literal search needle.
        if (
            isinstance(node, ast.Compare)
            and isinstance(node.ops[0], (ast.In, ast.NotIn))
            and child is node.left
            and isinstance(child, ast.Constant)
        ):
            continue
        yield from _walk_queries(child, constants, func)


def _branches(text: str) -> list[str]:
    return re.split(r"\bUNION(?:\s+ALL)?\b", text, flags=re.IGNORECASE)


def _optional_matches(text: str) -> list[str]:
    found = []
    for match in re.finditer(r"\bOPTIONAL\s+MATCH\b", text, re.IGNORECASE):
        tail = text[match.end() :]
        boundary = _CLAUSE.search(tail)
        end = match.end() + (boundary.start() if boundary else len(tail))
        found.append(text[match.start() : end])
    return found


def _call_bodies(text: str) -> list[str]:
    found = []
    for match in re.finditer(r"\bCALL\s*\{", text):
        index = match.end()
        depth = 1
        while index < len(text) and depth:
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
            index += 1
        found.append(text[match.end() : index - 1])
    return found


def _source_queries():
    queries = []
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        if "migrations" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for func, line, text in _walk_queries(tree, _module_constants(tree)):
            queries.append((path.name, func, line, text))
    return queries


def _audit() -> list[Violation]:
    violations = []
    for name, func, line, text in _source_queries():
        base = f"{name}:{func}:{line}"
        for index, branch in enumerate(_branches(text)):
            if not _has_generation(branch):
                violations.append(Violation(base, f"branch{index}", branch))
        for index, optional in enumerate(_optional_matches(text)):
            if not _has_generation(optional):
                violations.append(Violation(base, f"optional{index}", optional))
        for index, body in enumerate(_call_bodies(text)):
            for branch_index, branch in enumerate(_branches(body)):
                if not _has_generation(branch):
                    violations.append(
                        Violation(
                            base,
                            f"call{index}:branch{branch_index}",
                            branch,
                        )
                    )
    return violations


def _matching(violation: Violation, entries) -> list[Exemption]:
    return [
        entry
        for entry in entries
        if entry.query in violation.normalized
        and (not entry.projection_only or not _CYPHER.search(violation.text))
    ]


def _format(violation: Violation) -> str:
    return (
        f"{violation.query_id} ({violation.kind}) 缺少 generation 条件:\n"
        f"  {violation.normalized}"
    )


def test_every_cypher_branch_is_generation_scoped():
    queries = _source_queries()
    assert queries, "没有从源码里提取到任何 Cypher，提取器可能失效"
    assert len(queries) >= 50, f"只提取到 {len(queries)} 条 Cypher，疑似提取器失效"

    violations = _audit()
    registered = WHITELIST + KNOWN_GAPS
    unregistered = [v for v in violations if not _matching(v, registered)]
    assert not unregistered, "发现未登记的 generation 缺口:\n" + "\n".join(
        _format(v) for v in unregistered
    )


def test_admission_graph_matches_use_requested_generation():
    queries = [
        text
        for name, func, _, text in _source_queries()
        if (name, func) == ("coverage.py", "_read_admission_graph")
    ]
    assert len(queries) == 1
    branches = _branches(queries[0])
    assert len(branches) == 3
    for branch, (kind, expected_labels) in zip(
        branches,
        (
            ("inventory", ["SDADocument", "SDAChunk", "SDASection"]),
            ("evidence", ["SDAEvidence"]),
            ("owners", ["SDAEntity", "SDAEvidence"]),
        ),
        strict=True,
    ):
        assert f"RETURN '{kind}' AS kind" in branch
        bodies = _call_bodies(branch)
        assert len(bodies) == 1
        nodes = re.findall(r"\(\w+:(SDA\w+)\b([^)]*)\)", bodies[0])
        assert [label for label, _ in nodes] == expected_labels, kind
        for label, pattern in nodes:
            assert re.search(r"\bgeneration\s*:\s*\$generation\s*[,}]", pattern), (
                f"{kind} 的 {label} 未使用请求的 generation"
            )


def test_document_chunk_create_assigns_requested_generation():
    queries = [
        text
        for name, func, _, text in _source_queries()
        if (name, func) == ("document_stage.py", "write")
        and "CREATE (p:SDAEntity:SDAChunk)" in text
    ]
    assert len(queries) == 1
    assert re.search(
        r"\bSET\s+p\s*=\s*row\s*,\s*p\.generation\s*=\s*\$generation\s+CREATE\b",
        queries[0],
    )


def test_whitelist_entries_are_live_and_reasoned():
    violations = _audit()
    for entry in WHITELIST:
        assert entry.reason.strip(), f"白名单 {entry.query!r} 缺少理由"
        matched = [v for v in violations if _matching(v, (entry,))]
        assert matched, f"白名单项已过期，没有任何查询命中: {entry.query!r}"


def test_known_gaps_are_live_and_reasoned():
    violations = _audit()
    for entry in KNOWN_GAPS:
        assert entry.reason.strip(), f"已知缺口 {entry.query!r} 缺少说明"
        matched = [v for v in violations if _matching(v, (entry,))]
        assert matched, (
            f"已知缺口已不再命中任何查询（可能已修复），请从 KNOWN_GAPS 删除: "
            f"{entry.query!r}"
        )


def test_each_violation_has_at_most_one_exemption():
    registered = WHITELIST + KNOWN_GAPS
    for violation in _audit():
        matches = _matching(violation, registered)
        assert len(matches) <= 1, (
            f"同一处缺口命中多条豁免，需收窄白名单: {violation.normalized}\n"
            + "\n".join(entry.query for entry in matches)
        )

"""Keep the retired DTB direct host and credentials out of runtime requests."""

import ast
import re
from pathlib import Path

import pytest

SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src"
HTTP_CALLS = {
    "request",
    "get",
    "post",
    "put",
    "patch",
    "delete",
    "head",
    "stream",
    "Client",
    "AsyncClient",
    "Session",
    "Request",
    "urlopen",
}
LEGACY_HOST = re.compile(r"\bdtb\.pkfare\.io\b", re.IGNORECASE)
LEGACY_HEADERS = re.compile(r"\bsatoken(?:\s*=|$)|^x-requested-with$", re.IGNORECASE)


def _name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _literal_matches(expressions, bindings, pattern):
    matches = set()
    pending = list(expressions)
    visited = set()
    while pending:
        node = pending.pop()
        if node in visited:
            continue
        visited.add(node)
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and pattern.search(node.value)
        ):
            matches.add(node.lineno)
        pending.extend(bindings.get(_name(node), ()))
        pending.extend(ast.iter_child_nodes(node))
    return matches


def _violations(source):
    tree = ast.parse(source)
    bindings = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                # Include a header mapping populated by item assignment.
                name = _name(
                    target.value if isinstance(target, ast.Subscript) else target
                )
                if name is not None:
                    bindings.setdefault(name, []).append(node.value)
                    if isinstance(target, ast.Subscript):
                        bindings[name].append(target.slice)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            bindings.setdefault(_name(node.target), []).append(node.value)
        elif isinstance(node, ast.arguments):
            positional = node.posonlyargs + node.args
            defaults = zip(
                positional[len(positional) - len(node.defaults) :], node.defaults
            )
            for arg, value in [*defaults, *zip(node.kwonlyargs, node.kw_defaults)]:
                if value is not None:
                    bindings.setdefault(arg.arg, []).append(value)

    matches = set()
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or _name(call.func) not in HTTP_CALLS:
            continue
        url_index = 1 if _name(call.func) in {"Request", "request"} else 0
        urls = [
            *call.args[url_index : url_index + 1],
            *(
                kw.value
                for kw in call.keywords
                if kw.arg in {"url", "base_url", "host"}
            ),
        ]
        headers = [kw.value for kw in call.keywords if kw.arg in {"headers", "cookies"}]
        matches.update(_literal_matches(urls, bindings, LEGACY_HOST))
        matches.update(_literal_matches(headers, bindings, LEGACY_HEADERS))
    return sorted(matches)


@pytest.mark.parametrize(
    "source",
    [
        'client.get("https://dtb.pkfare.io/api/data-query/result/q")',
        'headers = {"Cookie": f"satoken={token}"}\nclient.request("GET", url, headers=headers)',
        'client.post(url, headers={"X-Requested-With": "XMLHttpRequest"})',
        'root = "https://dtb.pkfare.io"\nclient = httpx.Client(base_url=root)',
        'headers = {}\nheaders["Cookie"] = f"satoken={token}"\nclient.get(url, headers=headers)',
        'client.get(url, cookies={"satoken": token})',
    ],
)
def test_dtb_guard_detects_legacy_request_inputs(source):
    assert _violations(source)


def test_dtb_guard_allows_historical_value_rewrites_and_documentation():
    assert (
        _violations(
            '''
"""Former host was https://dtb.pkfare.io and used satoken."""
LEGACY_URL = "https://dtb.pkfare.io"
if stored_url == LEGACY_URL:
    stored_url = gateway_url
settings.get("satoken")
client.post(gateway_url, headers={"X-Agent-Key": key}, json={"text": LEGACY_URL})
'''
        )
        == []
    )


def test_runtime_has_no_legacy_dtb_requests():
    found = [
        f"{path.relative_to(SOURCE_ROOT)}:{line}"
        for path in sorted(SOURCE_ROOT.rglob("*.py"))
        for line in _violations(path.read_text(encoding="utf-8"))
    ]
    assert not found, "Legacy DTB request inputs found:\n" + "\n".join(found)

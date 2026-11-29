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
LEGACY_HOST = re.compile(
    r"^(?:(?:https?:)?//(?:[^/?#@]*@)?)?dtb\.pkfare\.io\.?(?=[:/?#]|$)",
    re.IGNORECASE,
)
LEGACY_HEADERS = re.compile(r"\bsatoken(?:\s*=|$)|^x-requested-with$", re.IGNORECASE)


def _name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _binding_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and _name(node.value) == "self":
        return "self." + node.attr
    return None


def _request_bindings(tree):
    scopes = {}
    parents = {}
    bindings = {}

    def bind(scope, name, *values):
        if name.startswith("self.") and isinstance(parents.get(scope), ast.ClassDef):
            scope = parents[scope]
        bindings.setdefault((scope, name), []).extend(values)

    def visit(node, scope):
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
        ):
            parents[node] = scope
            scope = node
        scopes[node] = scope
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                base = target.value if isinstance(target, ast.Subscript) else target
                if name := _binding_name(base):
                    bind(scope, name, node.value)
                    if isinstance(target, ast.Subscript):
                        bind(scope, name, target.slice)
        if isinstance(node, ast.arguments):
            args = node.posonlyargs + node.args
            defaults = [None] * (len(args) - len(node.defaults)) + node.defaults
            for arg, default in zip(
                args + node.kwonlyargs, defaults + node.kw_defaults
            ):
                bind(scope, arg.arg, *((default,) if default is not None else ()))
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(tree, tree)

    def resolve(node):
        name = _binding_name(node)
        if name is None:
            return ()
        scope = scopes[node]
        while scope is not None:
            if (scope, name) in bindings:
                return bindings[scope, name]
            scope = parents.get(scope)
        return ()

    return resolve


def _literal_matches(expressions, resolve, pattern):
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
        pending.extend(resolve(node))
        pending.extend(ast.iter_child_nodes(node))
    return matches


def _violations(source):
    tree = ast.parse(source)
    resolve = _request_bindings(tree)
    matches = set()
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        name = _name(call.func)
        if isinstance(call.func, ast.Attribute) and (
            (_name(call.func.value), name)
            in {("cookies", "set"), ("headers", "update")}
        ):
            values = [*call.args, *(kw.value for kw in call.keywords)]
            matches.update(_literal_matches(values, resolve, LEGACY_HEADERS))
        if name not in HTTP_CALLS:
            continue
        # request/stream accept method then URL. Request also has a URL-first form.
        url_args = 2 if name in {"Request", "request", "stream"} else 1
        urls = [
            *call.args[:url_args],
            *(
                kw.value
                for kw in call.keywords
                if kw.arg in {"url", "base_url", "host"}
            ),
        ]
        headers = [kw.value for kw in call.keywords if kw.arg in {"headers", "cookies"}]
        matches.update(_literal_matches(urls, resolve, LEGACY_HOST))
        matches.update(_literal_matches(headers, resolve, LEGACY_HEADERS))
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
        'client.stream("GET", "https://dtb.pkfare.io/result/q")',
        'urllib.request.Request("https://dtb.pkfare.io/result/q")',
        'client.cookies.set("satoken", token)\nclient.get(url)',
        'client.headers.update({"x-requested-with": "XMLHttpRequest"})\nclient.get(url)',
        """
ROOT = 'https://dtb.pkfare.io'
class Fetcher:
    def __init__(self, base_url=ROOT):
        self.base_url = base_url.rstrip('/')
    def fetch(self):
        client.get(self.base_url + '/result/q')
""",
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


def test_dtb_guard_does_not_treat_unrelated_local_variables_as_request_inputs():
    assert (
        _violations(
            """
def rewrite():
    url = "https://dtb.pkfare.io"
    return url

def fetch(url):
    client.get(url)
"""
        )
        == []
    )


def test_dtb_guard_matches_the_host_and_not_similar_domains_or_urls():
    assert (
        _violations(
            """
client.get("https://prefix-dtb.pkfare.io")
client.get("https://dtb.pkfare.io.example")
client.get("https://gateway.test/archived-hosts/dtb.pkfare.io")
"""
        )
        == []
    )

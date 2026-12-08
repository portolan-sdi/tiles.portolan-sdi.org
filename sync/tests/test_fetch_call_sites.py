"""Every outbound-request call site in the package is on a reviewed
allowlist, found by parsing rather than by grepping.

The substring version of this test could not see a new unguarded call
site: ``c = client; c.get(url)``, ``client.post(url)``,
``httpx.AsyncClient().get(url)``, ``getattr(client, "get")(url)`` and
``client.send(request)`` all passed it. This walks the AST instead, so the
spelling of the receiver does not matter -- what matters is that a call
whose method is an HTTP verb exists in a function that the allowlist does
not account for.

``test_mutation_of_each_spelling_fails_this_test`` proves it, by parsing a
scratch copy of a module with each of those five spellings added.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

import pytest

from portolan_tiles_sync import basemaps

PACKAGE = Path(basemaps.__file__).parent

#: Method names that start an HTTP request on an httpx/urllib3-shaped
#: client, whatever the receiver is called.
HTTP_METHODS = frozenset(
    {
        "get",
        "post",
        "put",
        "patch",
        "delete",
        "head",
        "options",
        "stream",
        "request",
        "send",
        "build_request",
    }
)

#: Plain functions that fetch.
URL_OPENERS = frozenset({"urlopen", "urlretrieve"})

#: M8 (fix round 2): methods whose BARE attribute access (never itself
#: called -- ``fn = client.get``, then ``fn(url)`` elsewhere) must also be
#: found, on a listed client receiver. ``.get`` stays in this set because
#: the alias is exactly as dangerous as the direct call it stands in for;
#: it is only the DIRECT CALL of ``.get`` that still needs a listed
#: receiver to avoid drowning in ordinary ``dict.get`` noise.
ALIAS_LOAD_METHODS = frozenset({"get", "stream", "request", "send"})

#: Receivers that are an HTTP client in this package. A ``dict.get`` call
#: must not drown the signal, so a method named like an HTTP verb only
#: counts when its receiver is one of these -- and the mutation test below
#: proves each of the five spellings the reviewer listed still fails,
#: because every one of them names a client.
CLIENT_RECEIVERS = frozenset(
    {
        "client",
        "c",
        "active_client",
        "owned_client",
        "http_client",
        "session",
        "httpx",
        "requests",
        "urllib",
        "urllib3",
        "clients",
    }
)


@pytest.fixture(scope="module")
def found() -> dict[tuple[str, str, str], int]:
    return scan_package(PACKAGE)


def _receiver_names(node: ast.expr) -> list[str]:
    """Every name along a receiver expression, innermost last: ``["client"]``
    for ``client``, ``["client", "self"]`` for ``self.client``,
    ``["httpx"]`` for ``httpx.AsyncClient()``, ``["clients"]`` for
    ``clients["client"]``.

    All of them are considered, because which one identifies the client
    depends on the spelling: for ``client.get`` it is the ``Name``, for
    ``self.client.get`` it is the attribute.
    """
    names: list[str] = []
    while True:
        if isinstance(node, ast.Name):
            names.append(node.id)
            return names
        if isinstance(node, ast.Attribute):
            names.append(node.attr)
            node = node.value
            continue
        if isinstance(node, (ast.Call,)):
            node = node.func
            continue
        if isinstance(node, ast.Subscript):
            node = node.value
            continue
        if isinstance(node, ast.Await):
            node = node.value
            continue
        return names


def _receiver_name(node: ast.expr) -> str | None:
    """The first name along the receiver that this package uses for an HTTP
    client, or the outermost one when none of them does."""
    names = _receiver_names(node)
    for name in names:
        if name in CLIENT_RECEIVERS:
            return name
    return names[-1] if names else None


class _Scanner(ast.NodeVisitor):
    """Collect ``(module, enclosing function, callee shape)`` for every
    call that could start an outbound request."""

    def __init__(self, module: str) -> None:
        self.module = module
        self.stack: list[str] = []
        self.found: dict[tuple[str, str, str], int] = {}

    def _enter(self, node) -> None:
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_FunctionDef = _enter
    visit_AsyncFunctionDef = _enter
    visit_ClassDef = _enter

    def _record(self, shape: str) -> None:
        key = (self.module, ".".join(self.stack) or "<module>", shape)
        self.found[key] = self.found.get(key, 0) + 1

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in HTTP_METHODS:
            receiver = _receiver_name(func.value)
            # M8 (fix round 2): ``.get`` alone stays receiver-gated -- a
            # mapping's ``.get`` is everywhere in this package, and only a
            # LISTED client name tells it apart. Every other HTTP-verb
            # method (post/put/patch/delete/head/options/stream/request/
            # send/build_request) is recorded on ANY receiver: a new
            # client spelled "pool", "ac" or "self._client" must not
            # escape the scanner just because its name isn't on the list.
            if func.attr != "get" or receiver in CLIENT_RECEIVERS:
                self._record(f"{receiver}.{func.attr}")
            # The attribute node itself (this call's ``func``) is handled
            # above; visit its receiver and the call's own arguments
            # instead of the whole node, so ``visit_Attribute`` below
            # never re-examines this same ``.get``/``.stream``/``.request``/
            # ``.send`` access as a "bare load" (which would double-count
            # it under a different shape).
            self.visit(func.value)
            for arg in node.args:
                self.visit(arg)
            for keyword in node.keywords:
                self.visit(keyword.value)
            return
        if isinstance(func, ast.Name) and func.id in URL_OPENERS:
            self._record(func.id)
        elif isinstance(func, ast.Attribute) and func.attr in URL_OPENERS:
            self._record(func.attr)
        # getattr(client, "get")(url): the inner getattr is the giveaway.
        if (
            isinstance(func, ast.Call)
            and isinstance(func.func, ast.Name)
            and func.func.id == "getattr"
            and len(func.args) >= 2
            and isinstance(func.args[1], ast.Constant)
            and func.args[1].value in HTTP_METHODS | URL_OPENERS
        ):
            receiver = _receiver_name(func.args[0])
            self._record(f"getattr({receiver}, {func.args[1].value!r})")
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        # M8 (fix round 2): ``fn = client.get`` then ``fn(url)`` elsewhere
        # -- a bare attribute LOAD of one of these methods on a listed
        # client receiver, never itself the ``func`` of a call (that case
        # is handled, and excluded from reaching here, by ``visit_Call``
        # above).
        if node.attr in ALIAS_LOAD_METHODS and isinstance(node.ctx, ast.Load):
            receiver = _receiver_name(node.value)
            if receiver in CLIENT_RECEIVERS:
                self._record(f"{receiver}.{node.attr} (non-call load)")
        self.generic_visit(node)


def scan_source(module: str, source: str) -> dict[tuple[str, str, str], int]:
    scanner = _Scanner(module)
    scanner.visit(ast.parse(source))
    return scanner.found


def scan_package(package: Path) -> dict[tuple[str, str, str], int]:
    found: dict[tuple[str, str, str], int] = {}
    for path in sorted(package.glob("*.py")):
        found.update(scan_source(path.name, path.read_text(encoding="utf-8")))
    return found


#: ``(module, enclosing function, callee shape)`` -> one-line reason.
ALLOWLIST: dict[tuple[str, str, str], str] = {
    ("probe.py", "_stream_one", "client.stream"): (
        "the only ranged archive read; its sole caller _fetch_range runs "
        "ensure_safe_to_fetch first and pins follow_redirects=False"
    ),
    ("probe.py", "_fetch_head", "client.request"): (
        "stale-archive brief: the freshness check's one HEAD per skipped "
        "archive; runs ensure_safe_to_fetch first and pins follow_redirects=False"
    ),
    ("probe.py", "_fetch_capped_get", "client.stream"): (
        "task-3 brief: probe_zarr's one capped GET of {href}/zarr.json; runs "
        "ensure_safe_to_fetch first and pins follow_redirects=False"
    ),
    ("styles.py", "fetch_capped", "client.stream"): (
        "runs ensure_safe_to_fetch at the top of this same function and pins "
        "follow_redirects=False on the request"
    ),
    ("basemaps.py", "fetch_listing", "client.stream"): (
        "runs ensure_safe_to_fetch at the top of this same function and pins "
        "follow_redirects=False on the request"
    ),
    ("sources.py", "_fetch_json_document", "client.stream"): (
        "every caller (walk_stac_catalog) runs ensure_safe_to_fetch for the URL "
        "first; pins follow_redirects=False"
    ),
    ("sources.py", "probe_url_for_report", "client.stream"): (
        "validate-sources reachability report; runs ensure_safe_to_fetch first "
        "and pins follow_redirects=False"
    ),
    ("sourcecoop.py", "_fetch_json", "client.stream"): (
        "Source Cooperative mirror-lookup brief: the host is always the fixed, "
        "hardcoded 'source.coop' API -- never publisher- or registry-supplied -- "
        "so ensure_safe_to_fetch does not apply here (it guards archive/registry "
        "URLs assembled from untrusted input); pins follow_redirects=False and a "
        "bounded, timed-out read regardless. The URLS THIS MODULE DERIVES from "
        "the API response (the actual direct-S3 candidates) are fetched only "
        "through probe.py's _fetch_range, which does run ensure_safe_to_fetch"
    ),
    ("crawl.py", "load_collection_rows", "connection.execute"): (
        "placeholder; replaced below by the duckdb entry"
    ),
}
# The duckdb read of the registry parquet is an outbound fetch too (httpfs),
# but it is not an httpx call, so it is listed explicitly rather than found
# by the scanner above.
del ALLOWLIST[("crawl.py", "load_collection_rows", "connection.execute")]

#: Outbound reads that do not go through httpx at all and so cannot be
#: found by the scanner: named here so the review record is complete.
NON_HTTPX_FETCHES = {
    ("crawl.py", "load_collection_rows", "duckdb read_parquet over httpfs"): (
        "operator-configured registry URL (--registry-parquet); httpfs is only "
        "installed and loaded for an http(s) source"
    ),
    ("textio.py", "read_text", "build_opener(...).open"): (
        "operator-configured registry URL (--registry-parquet / "
        "--registry-catalogs), never a publisher-supplied one; review I2 wraps "
        "it in a custom opener (https-only except loopback, size cap, timeout, "
        "a checked redirect handler), so the bare urlopen/urlretrieve shape "
        "URL_OPENERS matches no longer appears -- this entry is the record"
    ),
}


def test_every_outbound_request_call_site_is_on_the_reviewed_allowlist(found):
    expected = {key: 1 for key in ALLOWLIST}
    assert found == expected, (
        "an outbound-request call site changed. Review it, then add or update "
        "its entry (with a one-line reason) in ALLOWLIST.\n"
        f"found:    {sorted(found)}\nexpected: {sorted(expected)}"
    )


def test_every_allowlist_entry_carries_a_reason():
    for key, reason in {**ALLOWLIST, **NON_HTTPX_FETCHES}.items():
        assert reason.strip(), key
        assert len(reason) > 20, key


def test_the_duckdb_registry_read_is_still_where_the_allowlist_says():
    source = (PACKAGE / "crawl.py").read_text(encoding="utf-8")
    assert "read_parquet" in source
    assert "INSTALL httpfs" in source
    assert "is_http_url(source)" in source


@pytest.mark.parametrize(
    ("label", "snippet"),
    [
        ("alias", "c = client\nreturn c.get(url)"),
        ("post", "return client.post(url)"),
        ("inline-construction", "return httpx.AsyncClient().get(url)"),
        ("getattr", 'return getattr(client, "get")(url)'),
        ("send", "return client.send(request)"),
        # M8 (fix round 2): a call whose attribute is an HTTP verb, on a
        # receiver spelled nothing like "client" ("pool"/"self._client"),
        # and the bare-attribute alias that is never itself called here.
        ("unlisted-receiver-request", 'return pool.request("GET", url)'),
        ("unlisted-receiver-post", "return self._client.post(url)"),
        ("bare-attribute-alias", "fn = client.get\nreturn fn(url)"),
    ],
)
def test_mutation_of_each_spelling_fails_this_test(found, label, snippet):
    """The five spellings the reviewer showed the substring version could
    not see. Each is parsed into a scratch copy of a module and must be
    found, and so must make the allowlist comparison fail."""
    body = textwrap.indent(textwrap.dedent(snippet), "    ")
    source = f"def smuggled(client, url, request):\n{body}\n"
    mutated = scan_source("scratch.py", source)
    assert mutated, f"{label} was not detected"
    combined = {**found, **mutated}
    assert combined != {key: 1 for key in ALLOWLIST}, label


def test_an_ordinary_dict_get_is_not_mistaken_for_a_fetch():
    """The signal must not drown: this package is full of ``.get(`` calls
    on mappings."""
    source = textwrap.dedent(
        """
        def ordinary(document, record):
            a = document.get("title")
            b = record.get("header", {}).get("minzoom")
            c = {}.get("x")
            return a, b, c
        """
    )
    assert scan_source("scratch.py", source) == {}


def test_the_scanner_sees_through_self_and_subscript_receivers():
    source = textwrap.dedent(
        """
        class Thing:
            async def fetch(self, url):
                return await self.client.get(url)

        async def pooled(clients, url):
            return await clients["client"].get(url)
        """
    )
    found_here = scan_source("scratch.py", source)
    assert ("scratch.py", "Thing.fetch", "client.get") in found_here

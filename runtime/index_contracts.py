"""Conservative cross-repo contract evidence beyond literal HTTP calls.

Protocols: gRPC/protobuf, GraphQL root fields, messaging topics, OpenAPI-declared HTTP
operations, and dynamic/relative HTTP URLs (template tails, configured prefixes).

Every match is a *candidate*: it records declaration and call-site provenance, a
``confidence`` label and ``evidence`` kind, and is never a verified runtime dependency.
Dynamic references that cannot be resolved are listed as ``unresolved`` rather than
guessed.  Scans share file, byte, time and comparison budgets and report truncation.
Scanners are lexical (comment-stripped regexes, one AST pass for Python f-strings): shadowed
names, generated code and unusual wrappers can produce false positives or negatives.
"""
from __future__ import annotations

import ast
import re
import time
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

PROTOCOLS = ("grpc", "graphql", "messaging", "openapi", "http_dynamic")
FILE_BUDGET = 2000
FILE_BYTES = 512 * 1024
BYTE_BUDGET = 16 * 1024 * 1024
TIME_BUDGET = 3.0
MATCH_CAP = 500
_SCRIPT = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte"}
_CODE = _SCRIPT | {".py", ".go", ".java", ".kt", ".cs", ".rb", ".rs", ".php", ".scala", ".swift"}
_C_COMMENT = re.compile(r"/\*.*?\*/|//[^\n]*", re.S)
_HASH_COMMENT = re.compile(r"#[^\n]*")

# --- declarations ---------------------------------------------------------------

_PKG = re.compile(r"^\s*package\s+([\w.]+)\s*;", re.M)
_SERVICE = re.compile(r"\bservice\s+(\w+)\s*\{")
_RPC = re.compile(r"\brpc\s+(\w+)\s*\(")
_GQL_ROOT = re.compile(r"\b(?:extend\s+)?type\s+(Query|Mutation|Subscription)\s*\{")


def _strip(text: str, suffix: str) -> str:
    """Remove comments but keep newlines so line numbers stay right."""
    def blank(m: re.Match) -> str:
        return re.sub(r"[^\n]", " ", m.group(0))
    if suffix == ".py" or suffix == ".rb":
        return _HASH_COMMENT.sub(blank, text)
    if suffix in (".proto", ".graphql", ".gql"):
        out = _C_COMMENT.sub(blank, text)
        return _HASH_COMMENT.sub(blank, out) if suffix != ".proto" else out
    return _C_COMMENT.sub(blank, text)


def _line(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _block(text: str, open_pos: int) -> tuple[str, int]:
    depth, i = 0, open_pos
    while i < len(text):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[open_pos + 1:i], open_pos + 1
        i += 1
    return text[open_pos + 1:], open_pos + 1


def grpc_declarations(rel: str, text: str) -> list[dict[str, Any]]:
    clean = _strip(text, ".proto")
    pkg = (_PKG.search(clean) or [None, ""])[1] if _PKG.search(clean) else ""
    out = []
    for m in _SERVICE.finditer(clean):
        body, base = _block(clean, m.end() - 1)
        methods = [{"name": r.group(1), "line": _line(clean, base + r.start())} for r in _RPC.finditer(body)]
        out.append({"protocol": "grpc", "service": m.group(1), "package": pkg, "methods": methods,
                    "file": rel, "line": _line(clean, m.start()), "provenance": "proto-lexical"})
    return out


def graphql_declarations(rel: str, text: str) -> list[dict[str, Any]]:
    clean = _strip(text, ".graphql")
    out = []
    for m in _GQL_ROOT.finditer(clean):
        body, base = _block(clean, m.end() - 1)
        depth = 0
        for fm in re.finditer(r"[{}()]|(?<![\w\"])([A-Za-z_]\w*)\s*(?=[(:])", body):
            tok = fm.group(0)
            if tok in "({":
                depth += 1
            elif tok in ")}":
                depth -= 1
            elif depth == 0 and fm.group(1):
                out.append({"protocol": "graphql", "operation_type": m.group(1).lower(), "field": fm.group(1),
                            "file": rel, "line": _line(clean, base + fm.start()), "provenance": "graphql-sdl-lexical"})
    return out


# --- references ---------------------------------------------------------------

_SERVER_MARKERS = ("Servicer", "ImplBase", "Server")
_CLIENT_MARKERS = ("Stub", "Client", "BlockingStub", "FutureStub")


def grpc_references(rel: str, text: str, services: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    suffix = PurePosixPath(rel).suffix.lower()
    clean = _strip(text, suffix)
    out = []
    for name in services:
        if name not in clean:
            continue
        for m in re.finditer(rf"(?<![\w]){name}(Servicer|ImplBase|Stub|BlockingStub|FutureStub|Client|Server)\b"
                             rf"|\b(?:New|Register|add_){name}(Client|Server|Servicer_to_server)\b", clean):
            marker = m.group(1) or m.group(2) or ""
            role = "implementation" if marker.startswith(("Servicer", "ImplBase", "Server")) else "client"
            out.append({"protocol": "grpc", "service": name, "role": role, "file": rel, "line": _line(clean, m.start()),
                        "marker": m.group(0), "provenance": "grpc-symbol-lexical"})
    return out


_GQL_DOC = re.compile(r"(?:gql|graphql)\s*(?:\(\s*)?`([^`]*)`|[\"'`]\s*((?:query|mutation|subscription)\b[^\"'`]*\{[^\"'`]*)[\"'`]", re.S)


def graphql_references(rel: str, text: str, fields: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    out = []
    for dm in _GQL_DOC.finditer(text):
        doc = dm.group(1) or dm.group(2) or ""
        om = re.search(r"\b(query|mutation|subscription)\b[^{]*\{", doc) or re.search(r"\{", doc)
        if not om:
            continue
        body, _ = _block(doc, om.end() - 1)
        depth = 0
        for fm in re.finditer(r"[{}()]|([A-Za-z_]\w*)", body):
            tok = fm.group(0)
            if tok in "({":
                depth += 1
            elif tok in ")}":
                depth -= 1
            elif depth == 0 and fm.group(1) in fields:
                kind = (om.group(1) if om.re.groups else "query") or "query"
                out.append({"protocol": "graphql", "field": fm.group(1), "operation_type": kind, "file": rel,
                            "line": _line(text, dm.start()), "provenance": "graphql-document-lexical"})
    return out


_PRODUCE = re.compile(r"\.(?:publish|produce|send|sendMessage|send_message|publish_message)\s*\(\s*(?:topic\s*=\s*)?([\"'])([\w./:-]+)\1")
_CONSUME = re.compile(r"\.(?:subscribe|consume|on_message)\s*\(\s*(?:topic\s*=\s*)?([\"'])([\w./:-]+)\1"
                      r"|@(?:KafkaListener|RabbitListener|JmsListener|SqsListener)\s*\([^)]*?(?:topics|queues|destination|value)?\s*=?\s*\{?\s*([\"'])([\w./:-]+)\3")
_DYNAMIC_MSG = re.compile(r"\.(?:publish|produce|send|subscribe|consume)\s*\(\s*(?![\"'\s]|topic\s*=\s*[\"'])[^)\n]")


def messaging_references(rel: str, text: str) -> tuple[list[dict[str, Any]], int]:
    clean = _strip(text, PurePosixPath(rel).suffix.lower())
    out = []
    for m in _PRODUCE.finditer(clean):
        out.append({"protocol": "messaging", "role": "producer", "topic": m.group(2), "file": rel,
                    "line": _line(clean, m.start()), "provenance": "messaging-call-lexical"})
    for m in _CONSUME.finditer(clean):
        out.append({"protocol": "messaging", "role": "consumer", "topic": m.group(2) or m.group(4), "file": rel,
                    "line": _line(clean, m.start()), "provenance": "messaging-call-lexical"})
    return out, len(_DYNAMIC_MSG.findall(clean))


# --- dynamic / relative HTTP ----------------------------------------------------

_HTTP_VERBS = ("get", "post", "put", "patch", "delete", "head", "options")


def python_http_dynamic(rel: str, text: str) -> tuple[list[dict[str, Any]], int]:
    """f-string / concatenated URL arguments of requests/httpx calls: static prefix + `{}` params."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return [], 0
    aliases = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names
               if a.name in ("requests", "httpx")}
    out, unresolved = [], 0
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and node.args and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id in aliases
                and node.func.attr in _HTTP_VERBS):
            continue
        arg = node.args[0]
        if isinstance(arg, ast.Constant):
            continue  # literal case handled by the existing scanner
        if isinstance(arg, ast.JoinedStr):
            parts = ["".join(v.value for v in [p]) if isinstance(p, ast.Constant) else "{}" for p in arg.values]
            url = "".join(parts)
            kind = "template_param"
        else:
            unresolved += 1
            continue
        path = urlsplit(url).path if "://" in url else url
        if path.startswith("{}") or not path:
            unresolved += 1
            continue
        out.append({"protocol": "http_dynamic", "method": node.func.attr.upper(), "path": path, "file": rel,
                    "line": node.lineno, "kind": kind, "provenance": "python-ast-fstring"})
    return out, unresolved


_JS_TEMPLATE_CALL = re.compile(r"\b(?:fetch|axios\.(?:get|post|put|patch|delete)|\$http\.(?:get|post|put|patch|delete))\s*\(\s*`([^`]*)`")
_JS_RELATIVE_CALL = re.compile(r"\b(?:fetch|axios\.(?:get|post|put|patch|delete))\s*\(\s*([\"'])((?!https?:|/|\$)[\w.-]+(?:/[\w.{}:-]+)*)\1")


def script_http_dynamic(rel: str, text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    clean = _strip(text, ".js")
    out, unresolved = [], []
    for m in _JS_TEMPLATE_CALL.finditer(clean):
        raw = m.group(1)
        url = re.sub(r"\$\{[^}]*\}", "{}", raw)
        if "://" in url:
            url = urlsplit(url).path
        if not url.startswith("/"):
            unresolved.append({"file": rel, "line": _line(clean, m.start()), "reason": "template_without_literal_path"})
            continue
        verb = re.search(r"\.(get|post|put|patch|delete)\b", m.group(0))
        out.append({"protocol": "http_dynamic", "method": verb.group(1).upper() if verb else "GET", "path": url,
                    "file": rel, "line": _line(clean, m.start()), "kind": "template_param",
                    "provenance": "javascript-template-lexical"})
    for m in _JS_RELATIVE_CALL.finditer(clean):
        unresolved.append({"file": rel, "line": _line(clean, m.start()), "reason": "relative_url", "url": m.group(2)})
    return out, unresolved


def _path_match(pattern: str, path: str) -> bool:
    from runtime.index_frameworks import _path_matches

    a, b = pattern.strip("/").split("/"), path.strip("/").split("/")
    if len(a) != len(b):
        return False
    return all(x == y or y == "{}" or _path_matches(x, "v") and _path_matches(x, "v") for x, y in zip(a, b)) \
        or _path_matches(pattern, path.replace("{}", "x"))


# --- orchestration ---------------------------------------------------------------

class _TextCtx:
    """Minimal context exposing already-read (budgeted) text to the HTTP scanners."""

    def __init__(self, root: Any, text: str) -> None:
        self.root = root
        self._text = text

    def text(self, _rel: str) -> str:
        return self._text


class _Budget:
    def __init__(self) -> None:
        self.files = self.bytes = 0
        self.started = time.monotonic()
        self.reasons: set[str] = set()

    def read(self, ctx: Any, rel: str) -> str | None:
        from runtime.index_live import buffer_path

        if time.monotonic() - self.started >= TIME_BUDGET:
            self.reasons.add("time_budget")
            return None
        if self.files >= FILE_BUDGET:
            self.reasons.add("file_budget")
            return None
        safe = buffer_path(ctx.root, rel)
        if safe is None:
            return None
        self.files += 1
        try:
            size = (ctx.root / safe).stat().st_size
            if size > FILE_BYTES:
                self.reasons.add("file_byte_limit")
                return None
            if self.bytes + size > BYTE_BUDGET:
                self.reasons.add("byte_budget")
                return None
            with (ctx.root / safe).open("rb") as fh:
                raw = fh.read(size + 1)
        except OSError:
            self.reasons.add("source_changed")
            return None
        if len(raw) != size:
            self.reasons.add("source_changed")
            return None
        self.bytes += size
        return raw.decode("utf-8", errors="replace")

    def stopped(self) -> bool:
        return bool(self.reasons & {"time_budget", "file_budget", "byte_budget"})


def _provider_declarations(ctx: Any, bud: _Budget, want: set[str]) -> dict[str, Any]:
    grpc: dict[str, dict[str, Any]] = {}
    gql: dict[str, list[dict[str, Any]]] = {}
    for rel in sorted(ctx.files):
        suffix = PurePosixPath(rel).suffix.lower()
        if suffix == ".proto" and "grpc" in want or suffix in (".graphql", ".gql") and "graphql" in want:
            text = bud.read(ctx, rel)
            if text is None:
                if bud.stopped():
                    break
                continue
            if suffix == ".proto":
                for d in grpc_declarations(rel, text):
                    grpc.setdefault(d["service"], d)
            else:
                for d in graphql_declarations(rel, text):
                    gql.setdefault(d["field"], []).append(d)
    return {"grpc": grpc, "graphql": gql}


def find_contracts(ctx: Any, consumers: list[Any], protocols: list[str] | None = None, *, limit: int = 50,
                   base_prefixes: list[str] | None = None) -> dict[str, Any]:
    """Candidate contracts between ``ctx`` (provider) and ``consumers`` (graph contexts)."""
    want = set(protocols or PROTOCOLS) & set(PROTOCOLS)
    limit = max(1, min(MATCH_CAP, limit))
    bud = _Budget()
    decl = _provider_declarations(ctx, bud, want)
    openapi_ops: list[dict[str, Any]] = []
    if "openapi" in want or "http_dynamic" in want:
        from runtime import index_openapi

        for spec in index_openapi.find_spec_files(Path(ctx.root)):
            idx = index_openapi.load_spec(Path(ctx.root).resolve(), spec)
            if "error" not in idx:
                openapi_ops.extend(idx["operations"])
    http_routes: list[dict[str, Any]] = []
    if "http_dynamic" in want:
        from runtime.index_frameworks import _file_route, _python_routes

        packages: dict = {}
        for rel in sorted(ctx.files):
            if bud.stopped() or len(http_routes) >= MATCH_CAP:
                break
            if PurePosixPath(rel).suffix.lower() in (".py", ".js", ".jsx", ".ts", ".tsx"):
                try:
                    for r in (_python_routes(ctx, rel) if rel.endswith(".py") else _file_route(ctx, rel, packages)):
                        if r.get("methods") and r.get("router_prefix", "") is not None:
                            http_routes.append(r)
                except Exception:
                    continue
    prefixes = [""] + [p.rstrip("/") for p in (base_prefixes or []) if isinstance(p, str) and p.startswith("/")]

    matches: dict[str, list[dict[str, Any]]] = {p: [] for p in want}
    producers: dict[str, list[dict[str, Any]]] = {}
    consumed: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    dynamic_messaging = 0
    # Provider-side messaging references live in the provider repo too.
    scan_targets = [(ctx, True)] + [(c, False) for c in consumers if c.slug != ctx.slug]
    checked = []
    for other, is_provider in scan_targets:
        if not is_provider:
            checked.append(other.slug)
        for rel in sorted(other.files):
            if bud.stopped():
                break
            suffix = PurePosixPath(rel).suffix.lower()
            if suffix not in _CODE:
                continue
            text = bud.read(other, rel)
            if text is None:
                continue
            if "grpc" in want and decl["grpc"]:
                for ref in grpc_references(rel, text, decl["grpc"]):
                    d = decl["grpc"][ref["service"]]
                    if is_provider and ref["role"] == "client":
                        continue
                    side = "provider_impl" if is_provider else ref["role"]
                    method_ev = [m["name"] for m in d["methods"] if re.search(rf"\.{m['name']}\s*\(", text)][:5]
                    if not is_provider and ref["role"] == "client":
                        matches["grpc"].append({"protocol": "grpc", "declaration": {"repo": ctx.slug, **{k: d[k] for k in ("service", "package", "file", "line", "provenance")}},
                                                "call_site": {"repo": other.slug, **ref}, "methods_called_evidence": method_ev,
                                                "confidence": "candidate", "evidence": "service_symbol_name"})
                    elif is_provider and side == "provider_impl":
                        continue
            if "graphql" in want and decl["graphql"] and suffix in _SCRIPT | {".py"} and not is_provider:
                for ref in graphql_references(rel, text, decl["graphql"]):
                    for d in decl["graphql"][ref["field"]]:
                        matches["graphql"].append({"protocol": "graphql", "declaration": {"repo": ctx.slug, **d},
                                                   "call_site": {"repo": other.slug, **ref},
                                                   "confidence": "candidate", "evidence": "root_field_name"})
            if "messaging" in want:
                refs, dyn = messaging_references(rel, text)
                dynamic_messaging += dyn
                for r in refs:
                    r["repo"] = other.slug
                    (producers.setdefault(r["topic"], []) if r["role"] == "producer" else consumed).append(r)
            if "http_dynamic" in want or "openapi" in want:
                dyn_calls: list[dict[str, Any]] = []
                if suffix == ".py":
                    dyn_calls, n = python_http_dynamic(rel, text)
                    if n:
                        unresolved.append({"repo": other.slug, "file": rel, "reason": "non_literal_url", "count": n})
                elif suffix in _SCRIPT:
                    dyn_calls, rest = script_http_dynamic(rel, text)
                    unresolved.extend({"repo": other.slug, **u} for u in rest[:20])
                if not is_provider:
                    from runtime.index_frameworks import _javascript_fetch_calls, _requests_calls

                    literal = []
                    try:
                        if suffix == ".py":
                            literal = list(_requests_calls(_TextCtx(other.root, text), rel))
                        elif suffix in _SCRIPT:
                            literal = list(_javascript_fetch_calls(_TextCtx(other.root, text), rel))
                    except Exception:
                        literal = []
                    if "openapi" in want:
                        for call in literal + dyn_calls:
                            for op in openapi_ops:
                                if call["method"] == op["method"] and any(_path_match(pre + op["path"], call["path"]) for pre in prefixes):
                                    matches["openapi"].append({
                                        "protocol": "openapi", "declaration": {"repo": ctx.slug, "spec": op["spec"], "pointer": op["pointer"],
                                                                                "operation_id": op["operation_id"], "path": op["path"], "method": op["method"]},
                                        "call_site": {"repo": other.slug, **call}, "confidence": "candidate",
                                        "evidence": "openapi_path_method_template"})
                    if "http_dynamic" in want:
                        for call in dyn_calls:
                            for route in http_routes:
                                rp = route.get("router_prefix", "")
                                for pre in prefixes:
                                    eff = pre + rp.rstrip("/") + "/" + route["path"].lstrip("/")
                                    if call["method"] in route["methods"] and _path_match(eff, call["path"]):
                                        matches["http_dynamic"].append({
                                            "protocol": "http_dynamic",
                                            "declaration": {"repo": ctx.slug, "file": route["file"], "handler": route.get("handler"),
                                                            "candidate_path": eff, "framework": route.get("framework")},
                                            "call_site": {"repo": other.slug, **call},
                                            "confidence": "candidate",
                                            "evidence": "prefix_assumed" if pre else "template_param_segments"})
                                        break
        if bud.stopped():
            break
    if "messaging" in want:
        for c in consumed:
            for p in producers.get(c["topic"], []):
                if p["repo"] != c["repo"]:
                    matches["messaging"].append({"protocol": "messaging", "declaration": p, "call_site": c,
                                                 "confidence": "candidate", "evidence": "literal_topic_name",
                                                 "topic": c["topic"]})
        if dynamic_messaging:
            unresolved.append({"reason": "dynamic_topic_or_queue", "count": dynamic_messaging})
    truncated = bool(bud.reasons)
    result_matches: dict[str, Any] = {}
    for proto, rows in matches.items():
        rows = sorted(rows, key=lambda m: (m["call_site"]["repo"], m["call_site"]["file"], m["call_site"]["line"]))
        if len(rows) > limit:
            truncated = True
        result_matches[proto] = rows[:limit]
    return {"repo": ctx.slug, "protocols": sorted(want), "checked_repos": checked, "matches": result_matches,
            "unresolved": unresolved[:100], "truncated": truncated, "truncation_reasons": sorted(bud.reasons),
            "files_scanned": bud.files, "bytes_scanned": bud.bytes,
            "declarations": {"grpc_services": len(decl["grpc"]), "graphql_fields": len(decl["graphql"]),
                             "openapi_operations": len(openapi_ops), "http_routes": len(http_routes)},
            "limitations": "Candidates only: name/template matches never prove a runtime dependency. gRPC matches use service "
                           "symbol names, GraphQL uses root field names inside gql/document strings, messaging uses literal topic "
                           "names, OpenAPI uses declared path templates. Generated clients, dynamic names, gateways and multiple "
                           "deployments are not resolved; absence of a match is not proof of no dependency."}

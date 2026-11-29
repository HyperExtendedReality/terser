"""Evidence-backed repository graph and coverage queries."""
from __future__ import annotations

import ast
import sqlite3
from collections import defaultdict, deque
from contextlib import closing
from dataclasses import asdict, dataclass
from itertools import chain
from pathlib import Path
from typing import Any
from xml.etree import ElementTree


@dataclass(frozen=True, order=True)
class Edge:
    source: str
    target: str
    kind: str
    file: str
    line: int
    provenance: str


def _selector(ctx: Any, args: dict[str, Any], *, scip: bool = False) -> tuple[list[str], dict[str, Any] | None]:
    ref = str(args.get("symbol") or args.get("symbol_id") or args.get("file_path") or "").strip()
    if ref in ctx.files:
        return [ref], None
    exact = [s["id"] for s in ctx.symbols if s["id"] == ref]
    choices = exact or [
        s["id"] for s in ctx.symbols if ref in (s.get("qualified_name"), s.get("name"))
    ]
    if len(choices) == 1:
        return choices, None
    if choices:
        return [], {"error": f"Ambiguous symbol `{ref}`. Pass an indexed symbol ID.", "candidates": choices[:30]}
    if scip and len(ref.split()) >= 5:
        from runtime import index_analysis

        result = index_analysis.scip_reference_result(ctx, ref, args)
        if result and "error" in result:
            return [], result
        if result and result["definition_sites"]:
            return result["definitions"] or [result["scip_symbol"]], None
    return [], {"error": "Provide an indexed symbol ID, symbol name, or repo-relative file path."}


def _python_tree(ctx: Any, rel: str) -> ast.Module | None:
    text = ctx.text(rel)
    if text is not None:
        try:
            return ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            pass
    return None


def _dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else ""
    return ""


def _module(rel: str) -> str:
    path = rel.removesuffix(".py")
    return path.removesuffix("/__init__").replace("/", ".")


def _imports(node: ast.Import | ast.ImportFrom, rel: str) -> list[tuple[str, str]]:
    if isinstance(node, ast.Import):
        return [(a.asname or a.name.split(".")[0], a.name if a.asname else a.name.split(".")[0])
                for a in node.names]
    package = _module(rel).split(".") if rel.endswith("/__init__.py") else _module(rel).split(".")[:-1]
    if node.level and node.level > len(package):
        return []
    parts = package[:len(package) - node.level + 1] if node.level else []
    if node.module:
        parts.append(node.module)
    return [(a.asname or a.name, ".".join(parts + [a.name])) for a in node.names if a.name != "*"]


def _evidence(ctx: Any) -> tuple[set[Edge], dict[str, str]]:
    from runtime import index_analysis

    files = set(ctx.files)
    symbols: defaultdict[str, list[dict]] = defaultdict(list)
    definitions: defaultdict[tuple[str, int], list[dict]] = defaultdict(list)
    node_file = {f: f for f in files}
    qualified: defaultdict[str, list[str]] = defaultdict(list)
    for sym in ctx.symbols:
        rel, sid = sym["file"], sym["id"]
        symbols[rel].append(sym)
        definitions[(rel, sym["start_line"])].append(sym)
        node_file[sid] = rel
        if rel.endswith(".py"):
            qualified[f"{_module(rel)}.{sym['qualified_name']}"].append(sid)
    for local in symbols.values():
        local.sort(key=lambda s: (s["end_line"] - s["start_line"], -s["start_line"], s["id"]))

    def owner(rel: str, line: int) -> str:
        return next((s["id"] for s in symbols[rel] if s["start_line"] <= line <= s["end_line"]), rel)

    edges: set[Edge] = set()
    modules = {_module(f): f for f in sorted(files) if f.endswith(".py")}
    for rel in sorted(files):
        if not rel.endswith(".py") or (tree := _python_tree(ctx, rel)) is None:
            continue
        bindings: defaultdict[str, set[str]] = defaultdict(set)
        shadowed: defaultdict[str, set[str]] = defaultdict(set)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                shadowed[owner(rel, node.lineno)].add(node.id)
            elif isinstance(node, ast.arg):
                shadowed[owner(rel, node.lineno)].add(node.arg)
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            imports = _imports(node, rel)
            for binding, target in imports:
                if node in tree.body:
                    bindings[binding].add(target)
                else:
                    shadowed[owner(rel, node.lineno)].add(binding)
                mod = target if target in modules else target.rpartition(".")[0]
                if mod in modules and modules[mod] != rel:
                    edges.add(Edge(owner(rel, node.lineno), modules[mod], "imports", rel, node.lineno, "python-ast"))
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in modules and modules[alias.name] != rel:
                        edges.add(Edge(owner(rel, node.lineno), modules[alias.name], "imports", rel, node.lineno, "python-ast"))

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                relations = [("calls", node.func)]
            elif isinstance(node, ast.ClassDef):
                relations = [("inherits", base) for base in node.bases]
            else:
                continue
            for kind, expr in relations:
                name = _dotted(expr)
                if not name:
                    continue
                first, _, rest = name.partition(".")
                src = owner(rel, node.lineno)
                if first in shadowed[src] or first in shadowed[rel]:
                    continue
                resolved = bindings.get(first) or {f"{_module(rel)}.{first}"}
                candidates = {sid for prefix in resolved
                              for sid in qualified.get(f"{prefix}.{rest}" if rest else prefix, ())}
                if len(candidates) == 1:
                    target = next(iter(candidates))
                    edges.add(Edge(src, target, kind, rel, node.lineno, "python-ast"))

    db = index_analysis._scip_db(ctx)
    if db.is_file():
        try:
            with closing(sqlite3.connect(str(db), timeout=3.0)) as conn:
                rows = conn.execute("SELECT symbol, name, file, line, is_def FROM scip_occ").fetchall()
        except sqlite3.Error:
            rows = []
        targets: defaultdict[str, set[str]] = defaultdict(set)
        for identity, name, rel, line, is_def in rows:
            if is_def and rel in files:
                matching = [s["id"] for s in definitions[(rel, line)] if s["name"] == name]
                if len(matching) == 1:
                    targets[identity].update(matching)
                else:
                    node_file[identity] = rel
                    targets[identity].add(identity)
        for identity, _, rel, line, is_def in rows:
            if not is_def and rel in files and len(targets[identity]) == 1:
                target = next(iter(targets[identity]))
                edges.add(Edge(owner(rel, line), target, "references", rel, line, "scip"))
    return edges, node_file


def _walk(
    edges: set[Edge], seeds: list[str], directions: tuple[str, ...], depth: int, limit: int,
) -> tuple[list[Edge], dict[str, tuple[Edge, ...]], bool]:
    adjacency: defaultdict[tuple[str, str], list[tuple[str, Edge]]] = defaultdict(list)
    for edge in sorted(edges):
        adjacency["out", edge.source].append((edge.target, edge))
        adjacency["in", edge.target].append((edge.source, edge))
    frontier = deque((seed, 0, ()) for seed in seeds)
    seen = set(seeds)
    routes = {}
    hits = []
    emitted = set()
    while frontier:
        current, hops, route = frontier.popleft()
        if hops >= depth:
            continue
        for direction in directions:
            for neighbor, edge in adjacency[direction, current]:
                if edge not in emitted:
                    if len(hits) == limit:
                        return hits, routes, True
                    emitted.add(edge)
                    hits.append(edge)
                if neighbor not in seen:
                    seen.add(neighbor)
                    path = (*route, edge)
                    routes[neighbor] = path
                    frontier.append((neighbor, hops + 1, path))
    return hits, routes, False


_REACH_EPOCH = 0


def precompute_reachability(
    edges: set[Edge],
    seeds: list[str] | None = None,
) -> dict[str, Any]:
    """Precompute depth-1/2/3 incoming reachability sets with atomic epoch publication."""
    global _REACH_EPOCH
    incoming: defaultdict[str, set[str]] = defaultdict(set)
    all_nodes: set[str] = set()
    for e in edges:
        incoming[e.target].add(e.source)
        all_nodes.add(e.source)
        all_nodes.add(e.target)
    targets = list(seeds) if seeds is not None else sorted(all_nodes)
    d1: dict[str, list[str]] = {}
    d2: dict[str, list[str]] = {}
    d3: dict[str, list[str]] = {}
    for node in targets:
        s1 = incoming.get(node, set())
        s2: set[str] = set()
        for p1 in s1:
            s2.update(incoming.get(p1, set()))
        s2 -= s1 | {node}
        s3: set[str] = set()
        for p2 in s2:
            s3.update(incoming.get(p2, set()))
        s3 -= s1 | s2 | {node}
        d1[node] = sorted(s1)
        d2[node] = sorted(s2)
        d3[node] = sorted(s3)
    _REACH_EPOCH += 1
    return {
        "reach_epoch": _REACH_EPOCH,
        "reach_complete": True,
        "d1": d1,
        "d2": d2,
        "d3": d3,
    }


def fast_blast_radius(reach_index: dict[str, Any], seed_ids: list[str]) -> dict[str, Any]:
    """O(seeds) blast-radius lookup against a precomputed depth-3 reachability index."""
    if not reach_index.get("reach_complete"):
        return {"reach_complete": False, "impacted": []}
    seen: dict[str, int] = {}
    for seed in seed_ids:
        for depth, key in ((1, "d1"), (2, "d2"), (3, "d3")):
            for caller in (reach_index.get(key) or {}).get(seed, ()):
                if caller not in seen or depth < seen[caller]:
                    seen[caller] = depth
    ranked = [{"node": n, "depth": d} for n, d in sorted(seen.items(), key=lambda kv: (kv[1], kv[0]))]
    return {
        "reach_epoch": reach_index.get("reach_epoch", 0),
        "reach_complete": True,
        "impacted": ranked,
    }


def get_code_graph(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    seeds, error = _selector(ctx, args, scip=True)
    if error:
        return error
    direction = str(args.get("direction") or "both")
    if direction not in ("in", "out", "both"):
        return {"error": "direction must be in, out, or both."}
    kinds = args.get("kinds")
    if kinds is not None and (not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds)):
        return {"error": "kinds must be a list of edge type names."}
    edges, _ = _evidence(ctx)
    if kinds is not None:
        edges = {e for e in edges if e.kind in kinds}
    depth = max(1, min(6, int(args.get("depth") or 2)))
    limit = max(1, min(500, int(args.get("limit") or 75)))
    hits, _, truncated = _walk(edges, seeds, ("in", "out") if direction == "both" else (direction,), depth, limit)
    return {"repo": ctx.slug, "seeds": seeds, "edges": [asdict(e) for e in hits], "truncated": truncated}


def get_test_impact(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    from runtime import index_analysis, index_mcp

    if any(args.get(key) for key in ("symbol", "symbol_id", "file_path")):
        seeds, error = _selector(ctx, args, scip=True)
        if error:
            return error
    else:
        changes = index_mcp._action_get_changed_symbols(ctx, args)
        if "error" in changes:
            return changes
        current_ids = {s["id"] for s in ctx.symbols}
        files = set(ctx.files)
        seeds = []
        for change in changes["files"]:
            rel = change["file"]
            if rel not in files:
                continue
            changed = [s["id"] for s in change["symbols"] if s["id"] in current_ids]
            seeds.extend(changed)
            if not changed or change["module_level"]:
                seeds.append(rel)
    seed_files = set(seeds).intersection(ctx.files)
    seeds = list(dict.fromkeys(chain(seeds, (s["id"] for s in ctx.symbols if s["file"] in seed_files))))
    if not seeds:
        return {"repo": ctx.slug, "seeds": [], "tests": [], "truncated": False}
    edges, node_file = _evidence(ctx)
    depth = max(1, min(8, int(args.get("depth") or 4)))
    limit = max(1, min(100, int(args.get("limit") or 30)))
    _, routes, truncated = _walk(edges, seeds, ("in",), depth, 2000)
    globs = index_analysis._test_globs(ctx)
    by_file = {}
    for node, route in chain(((seed, ()) for seed in seeds), routes.items()):
        rel = node_file.get(node)
        if rel is None:
            continue
        if index_analysis._is_test(rel, globs) and (
            rel not in by_file or len(route) < by_file[rel]["depth"]
        ):
            by_file[rel] = {"file": rel, "test": node, "depth": len(route),
                            "evidence": [asdict(edge) for edge in reversed(route)]}
    tests = sorted(by_file.values(), key=lambda test: (test["depth"], test["file"]))
    return {"repo": ctx.slug, "seeds": seeds, "tests": tests[:limit],
            "truncated": truncated or len(by_file) > limit}


def _coverage_rows(path: Path):
    if path.suffix.lower() == ".xml":
        root = ElementTree.parse(path).getroot()
        if root.tag != "coverage":
            raise ValueError("expected a Cobertura coverage report")
        for cls in root.findall(".//class"):
            for line in cls.findall("./lines/line"):
                yield cls.attrib["filename"], int(line.attrib["number"]), int(line.attrib["hits"])
        return
    source = ""
    with path.open(encoding="utf-8-sig") as stream:
        for line in stream:
            if line.startswith("SF:"):
                source = line[3:].strip()
            elif line.startswith("DA:") and source:
                number, hits, *_ = line[3:].split(",")
                yield source, int(number), int(hits)
            elif line.startswith("end_of_record"):
                source = ""


def get_symbol_coverage(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    seeds, error = _selector(ctx, args)
    if error:
        return error
    path = Path(str(args.get("path") or "lcov.info"))
    if not path.is_absolute():
        path = ctx.root / path
    sym = next((s for s in ctx.symbols if s["id"] == seeds[0]), None)
    rel = sym["file"] if sym else seeds[0]
    line_hits: dict[int, int] = {}
    target = (ctx.root / rel).resolve()
    try:
        for source, number, hits in _coverage_rows(path):
            source_path = Path(source.replace("\\", "/"))
            if source_path.is_absolute():
                matches = source_path == target
            else:
                matches = source_path == Path(rel)
            if matches and (sym is None or sym["start_line"] <= number <= sym["end_line"]):
                line_hits[number] = max(hits, line_hits.get(number, 0))
    except (OSError, ElementTree.ParseError, KeyError, ValueError) as exc:
        return {"error": f"Could not read coverage report {path}: {exc}"}
    covered = sorted(n for n, hits in line_hits.items() if hits > 0)
    missed = sorted(set(line_hits) - set(covered))
    return {"repo": ctx.slug, "symbol": seeds[0], "file": rel, "report": str(path),
            "measured_lines": len(line_hits), "covered_lines": len(covered), "uncovered_lines": missed,
            "percent": round(100 * len(covered) / len(line_hits), 2) if line_hits else None}


_STRUCTURES = {
    "call": (ast.Call,), "function": (ast.FunctionDef, ast.AsyncFunctionDef),
    "class": (ast.ClassDef,), "import": (ast.Import, ast.ImportFrom),
    "assignment": (ast.Assign, ast.AnnAssign, ast.AugAssign), "raise": (ast.Raise,),
    "try": tuple(node for node in (ast.Try, getattr(ast, "TryStar", None)) if node),
    "with": (ast.With, ast.AsyncWith),
}


def _structural_names(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Call):
        return [_dotted(node.func)]
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        prefix = f"{node.module}." if isinstance(node, ast.ImportFrom) and node.module else ""
        return [f"{prefix}{alias.name}" for alias in node.names]
    if isinstance(node, ast.Assign):
        return [_dotted(target) for target in node.targets]
    if isinstance(node, (ast.AnnAssign, ast.AugAssign)):
        return [_dotted(node.target)]
    if isinstance(node, ast.Raise) and node.exc:
        return [_dotted(node.exc.func if isinstance(node.exc, ast.Call) else node.exc)]
    return [getattr(node, "name", "")]


_TS_STRUCTURES = {
    "call": {"call_expression", "method_invocation", "invocation_expression", "function_call_expression",
             "member_call_expression", "scoped_call_expression", "call"},
    "function": {"function_declaration", "generator_function_declaration", "function_definition",
                 "function_item", "method_declaration", "method_definition", "local_function_statement",
                 "method", "singleton_method"},
    "class": {"class_declaration", "class_definition", "class_specifier", "class"},
    "import": {"import_statement", "import_declaration", "use_declaration", "using_directive",
               "import_directive", "preproc_include"},
    "assignment": {"assignment_expression", "assignment_statement", "augmented_assignment_expression"},
    "raise": {"throw_statement", "throw_expression", "raise_statement"},
    "try": {"try_statement", "try_expression", "try_block"},
    "with": {"with_statement"},
}


def _tree_sitter_structures(ctx: Any, rel: str, parser: Any, kind: str):
    from runtime import index_mcp

    text = ctx.text(rel)
    if text is None:
        return
    source = text.encode("utf-8")
    try:
        tree = parser.parse(source)
    except (ValueError, RuntimeError):
        return
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.is_missing or node.is_error:
            continue
        stack.extend(reversed(node.named_children))
        if node.type not in _TS_STRUCTURES[kind]:
            continue
        field_names = {"call": ("function", "name", "method"), "assignment": ("left",),
                       "import": ("source", "argument", "path")}.get(kind, ("name",))
        fields = [child for field in field_names if (child := node.child_by_field_name(field)) is not None]
        names = [index_mcp._ts_text(field, source).strip("'\"") for field in fields]
        if kind == "call" and node.type == "method_invocation" and names:
            receiver = node.child_by_field_name("object")
            if receiver is not None:
                names.insert(0, f"{index_mcp._ts_text(receiver, source)}.{names[0]}")
        yield node.start_point[0] + 1, node.end_point[0] + 1, names


def find_structural_matches(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    from runtime.index_mcp import _TS_LANG_BY_EXT, _ts_parser

    kind = str(args.get("kind") or "call")
    if kind not in _STRUCTURES:
        return {"error": f"kind must be one of: {', '.join(_STRUCTURES)}."}
    name = str(args.get("name") or "")
    language = str(args.get("language") or "").lower()
    languages = {"python", *_TS_LANG_BY_EXT.values()}
    if language and language not in languages:
        return {"error": f"Unsupported language. Choose from: {', '.join(sorted(languages))}."}
    if language and language != "python" and _ts_parser(language) is None:
        return {"error": f"The tree-sitter parser for {language} is unavailable."}
    limit = max(1, min(500, int(args.get("limit") or 50)))
    matches = []
    for rel in sorted(ctx.files):
        suffix = Path(rel).suffix.lower()
        parser_language = "python" if suffix == ".py" else _TS_LANG_BY_EXT.get(suffix)
        if not parser_language or (language and parser_language != language):
            continue
        if parser_language == "python":
            if (tree := _python_tree(ctx, rel)) is None:
                continue
            nodes = sorted((node for node in ast.walk(tree) if isinstance(node, _STRUCTURES[kind])),
                           key=lambda node: (node.lineno, node.col_offset))
            positions = ((node.lineno, node.end_lineno, _structural_names(node)) for node in nodes)
            provenance = "python-ast"
        else:
            parser = _ts_parser(parser_language)
            if parser is None:
                continue
            positions = _tree_sitter_structures(ctx, rel, parser, kind)
            provenance = f"tree-sitter:{parser_language}"
        for line, end_line, names in positions:
            if name and not any(name in (n, n.replace("::", ".").replace("->", ".").rsplit(".", 1)[-1])
                                for n in names):
                continue
            if len(matches) == limit:
                return {"repo": ctx.slug, "kind": kind, "matches": matches, "truncated": True}
            matches.append({"file": rel, "line": line, "end_line": end_line,
                            "names": [n for n in names if n], "provenance": provenance})
    return {"repo": ctx.slug, "kind": kind, "matches": matches, "truncated": False}


def find_cross_repo_references(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    from runtime import index_analysis, index_mcp

    ref = str(args.get("symbol") or args.get("symbol_id") or "")
    origin = index_analysis.scip_reference_result(ctx, ref, args)
    if not origin:
        return {"error": "Import SCIP data and provide a symbol with a global SCIP identity."}
    if "error" in origin:
        return origin
    identity = origin["scip_symbol"]
    repos = args.get("repos")
    if repos is None:
        repos = [repo["repo"] for repo in index_mcp.dispatch_action("list_repos", {}, env=ctx.env)["repos"]]
    if not isinstance(repos, list) or not all(isinstance(r, str) for r in repos):
        return {"error": "repos must be a list of indexed repository names."}
    limit = max(1, min(100, int(args.get("limit") or 40)))
    checked, unavailable, matches = [], [], []
    seen = {ctx.slug}
    truncated = False
    for repo in dict.fromkeys(repos):
        other = index_mcp._graph_ctx({"repo": repo}, ctx.env)
        if isinstance(other, dict):
            unavailable.append(repo)
            continue
        if other.slug in seen:
            continue
        seen.add(other.slug)
        if len(checked) == 50:
            truncated = True
            break
        db = index_analysis._scip_db(other)
        if not db.is_file():
            unavailable.append(other.slug)
            continue
        try:
            with closing(sqlite3.connect(str(db), timeout=3.0)) as conn:
                conn.execute("SELECT 1 FROM scip_occ LIMIT 1")
        except sqlite3.Error:
            unavailable.append(other.slug)
            continue
        checked.append(other.slug)
        files = set(other.files)
        rows = index_analysis._scip_occurrences(other, "symbol", identity)
        for _, rel, line, is_def in sorted(set(rows)):
            if rel not in files:
                continue
            if len(matches) == limit:
                truncated = True
                break
            matches.append({"repo": other.slug, "file": rel, "line": line,
                            "kind": "definition" if is_def else "reference", "provenance": "scip"})
        if truncated:
            break
    return {"repo": ctx.slug, "scip_symbol": identity, "checked_repos": checked,
            "unavailable_repos": unavailable, "matches": matches, "truncated": truncated}


ACTIONS = {
    "get_code_graph": get_code_graph,
    "get_test_impact": get_test_impact,
    "get_symbol_coverage": get_symbol_coverage,
    "find_structural_matches": find_structural_matches,
    "find_cross_repo_references": find_cross_repo_references,
}

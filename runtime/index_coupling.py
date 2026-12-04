"""Coupling and architecture metrics over a file graph. Backlog item 243.

Pure functions over ``edges: iterable[(src_file, dst_file)]``. Deterministic: sorted
iteration everywhere and label propagation with a fixed seed order (no randomness).
Instability I = Ce / (Ca + Ce); it is ``None`` (unknown) for isolated files.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Iterable

MAX_NODES = 2000
MAX_ITERATIONS = 20


def compute_metrics(edges: Iterable[tuple[str, str]], nodes: Iterable[str] = ()) -> dict[str, dict[str, Any]]:
    out_n: defaultdict[str, set[str]] = defaultdict(set)
    in_n: defaultdict[str, set[str]] = defaultdict(set)
    names = set(nodes)
    for src, dst in edges:
        names.update((src, dst))
        if src != dst:
            out_n[src].add(dst)
            in_n[dst].add(src)
    rows = {}
    for name in sorted(names):
        ca, ce = len(in_n[name]), len(out_n[name])
        rows[name] = {"file": name, "afferent": ca, "efferent": ce,
                      "instability": round(ce / (ca + ce), 3) if ca + ce else None}
    return rows


def cluster(edges: Iterable[tuple[str, str]], nodes: Iterable[str] = ()) -> dict[str, int]:
    """Deterministic label propagation on the undirected graph; labels renumbered by smallest member."""
    adj: defaultdict[str, set[str]] = defaultdict(set)
    names = set(nodes)
    for src, dst in edges:
        names.update((src, dst))
        if src != dst:
            adj[src].add(dst)
            adj[dst].add(src)
    order = sorted(names)
    label = {n: n for n in order}
    for _ in range(MAX_ITERATIONS):
        changed = False
        for n in order:
            if not adj[n]:
                continue
            votes: defaultdict[str, int] = defaultdict(int)
            for m in adj[n]:
                votes[label[m]] += 1
            best = min(votes, key=lambda lab: (-votes[lab], lab))
            if votes[best] > votes.get(label[n], 0) or (votes[best] == votes.get(label[n], 0) and best < label[n]):
                if best != label[n]:
                    label[n] = best
                    changed = True
        if not changed:
            break
    groups: defaultdict[str, list[str]] = defaultdict(list)
    for n in order:
        groups[label[n]].append(n)
    ranked = sorted(groups.values(), key=lambda members: members[0])
    return {n: idx for idx, members in enumerate(ranked) for n in members}


def coupling_report(edges: Iterable[tuple[str, str]], nodes: Iterable[str] = (), *, unresolved: dict[str, int] | None = None,
                    limit: int = 30, max_nodes: int = MAX_NODES, sort: str = "instability") -> dict[str, Any]:
    edge_set = sorted({(s, d) for s, d in edges if s != d})
    all_nodes = sorted(set(nodes) | {n for e in edge_set for n in e})
    capped = len(all_nodes) > max_nodes
    if capped:
        keep = set(all_nodes[:max_nodes])
        edge_set = [e for e in edge_set if e[0] in keep and e[1] in keep]
        all_nodes = all_nodes[:max_nodes]
    metrics = compute_metrics(edge_set, all_nodes)
    groups = cluster(edge_set, all_nodes)
    cross = sum(1 for s, d in edge_set if groups[s] != groups[d])
    if sort == "afferent":
        key = lambda r: (-r["afferent"], r["file"])  # noqa: E731
    elif sort == "efferent":
        key = lambda r: (-r["efferent"], r["file"])  # noqa: E731
    else:
        key = lambda r: (-(r["instability"] if r["instability"] is not None else -1), -r["efferent"], r["file"])  # noqa: E731
    rows = sorted(metrics.values(), key=key)
    members: defaultdict[int, list[str]] = defaultdict(list)
    for name, gid in groups.items():
        members[gid].append(name)
    clusters = [{"id": gid, "size": len(m), "files": sorted(m)[:10]} for gid, m in sorted(members.items(), key=lambda kv: (-len(kv[1]), kv[0]))]
    unresolved = unresolved or {}
    return {
        "nodes": len(all_nodes), "edges": len(edge_set), "node_cap_hit": capped,
        "files": rows[:limit], "files_truncated": len(rows) > limit,
        "clusters": clusters[:limit], "cluster_count": len(clusters),
        "cross_cluster_edges": cross,
        "unresolved_edges": {"total": sum(unresolved.values()), "by_file": dict(sorted(unresolved.items(), key=lambda kv: (-kv[1], kv[0]))[:10])},
        "label": "heuristic: metrics derive from statically resolved edges only. Unresolved/dynamic edges are not counted "
                 "in afferent/efferent values, so instability is a lower-confidence estimate; None means no edges (unknown).",
    }


def python_import_edges(files: dict[str, str]) -> tuple[list[tuple[str, str]], dict[str, int], int]:
    """(file->file edges, unresolved internal imports per file, external import count) from Python ASTs.

    "Unresolved internal" = the import's top-level package matches a package in this repo but no
    indexed file satisfies it; "external" = top-level package not in the repo (stdlib/third party).
    """
    import ast

    def mod(rel: str) -> str:
        return rel.removesuffix(".py").removesuffix("/__init__").replace("/", ".")

    modules = {mod(r): r for r in files if r.endswith(".py")}
    roots = {m.split(".")[0] for m in modules}
    edges: list[tuple[str, str]] = []
    unresolved: dict[str, int] = {}
    external = 0
    for rel in sorted(modules.values()):
        try:
            tree = ast.parse(files[rel] or "")
        except (SyntaxError, ValueError, RecursionError):
            unresolved[rel] = unresolved.get(rel, 0) + 1  # unparsable: imports unknown
            continue
        pkg = mod(rel).split(".") if rel.endswith("/__init__.py") else mod(rel).split(".")[:-1]
        for node in ast.walk(tree):
            targets: list[str] = []
            if isinstance(node, ast.Import):
                targets = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    if node.level > len(pkg) + 1:
                        continue
                    base = ".".join(pkg[:len(pkg) - node.level + 1] + ([node.module] if node.module else []))
                else:
                    base = node.module or ""
                targets = [base] + [f"{base}.{a.name}" if base else a.name for a in node.names]
            hit = False
            for t in targets:
                if t in modules and modules[t] != rel:
                    edges.append((rel, modules[t]))
                    hit = True
            if targets and not hit:
                head = targets[0].split(".")[0] if targets[0] else (pkg[0] if pkg else "")
                if node.__class__.__name__ == "ImportFrom" and node.level or head in roots:
                    if not any(t in modules for t in targets):
                        unresolved[rel] = unresolved.get(rel, 0) + 1
                else:
                    external += 1
    return edges, unresolved, external

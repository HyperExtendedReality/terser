"""Preview arbitrary edits against an in-memory overlay. Backlog item 244.

Nothing is written: the overlay is a dict copy of ``{rel: text}``. Symbol diffing is
Python-AST based; other languages yield ``symbols: unknown`` instead of "no changes".
Reference breakage is a heuristic whole-word scan and is labelled as such.
"""
from __future__ import annotations

import ast
import hashlib
import re
from typing import Any, Callable

MAX_EDITS = 50
MAX_EDIT_BYTES = 400_000
MAX_TOTAL_BYTES = 2_000_000
MAX_REFS = 100


def python_symbols(text: str) -> dict[str, dict[str, Any]] | None:
    """qualified name -> {line, kind, signature, digest}; None if unparsable."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return None
    out: dict[str, dict[str, Any]] = {}

    def visit(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                qn = prefix + node.name
                sig = ast.unparse(node.args) if not isinstance(node, ast.ClassDef) else ", ".join(ast.unparse(b) for b in node.bases)
                out[qn] = {"line": node.lineno, "kind": "class" if isinstance(node, ast.ClassDef) else "function",
                           "signature": sig,
                           "digest": hashlib.sha256(ast.dump(node, include_attributes=False).encode()).hexdigest()[:16]}
                visit(node.body, qn + ".")
    visit(tree.body, "")
    return out


def apply_edits(files: dict[str, str], edits: list[dict[str, Any]]) -> tuple[dict[str, str | None], list[str]]:
    """Return (overlay, errors). overlay maps edited rel -> new text (None means deleted). Input is untouched."""
    overlay: dict[str, str | None] = {}
    errors: list[str] = []
    total = 0
    for i, edit in enumerate(edits):
        rel = str(edit.get("file") or "").strip().replace("\\", "/")
        if not rel or rel.startswith("/") or ".." in rel.split("/") or ":" in rel.split("/")[0]:
            errors.append(f"edit {i}: file must be a repo-relative path")
            continue
        current = overlay[rel] if rel in overlay else files.get(rel)
        if edit.get("delete"):
            overlay[rel] = None
            continue
        if "content" in edit:
            new = edit["content"]
            if not isinstance(new, str):
                errors.append(f"edit {i}: content must be a string")
                continue
        elif "old" in edit and "new" in edit:
            old, rep = edit["old"], edit["new"]
            if not isinstance(old, str) or not isinstance(rep, str) or not old:
                errors.append(f"edit {i}: old/new must be strings and old non-empty")
                continue
            if current is None:
                errors.append(f"edit {i}: {rel} is not an indexed readable file")
                continue
            if current.count(old) != 1:
                errors.append(f"edit {i}: `old` must match exactly once in {rel} (found {current.count(old)})")
                continue
            new = current.replace(old, rep, 1)
        else:
            errors.append(f"edit {i}: provide content, old+new, or delete")
            continue
        size = len(new.encode("utf-8", "replace"))
        total += size
        if size > MAX_EDIT_BYTES or total > MAX_TOTAL_BYTES:
            errors.append(f"edit {i}: size cap exceeded ({MAX_EDIT_BYTES} per edit, {MAX_TOTAL_BYTES} total bytes)")
            continue
        overlay[rel] = new
    return overlay, errors


def _module_names(rel: str) -> set[str]:
    mod = rel.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
    return {mod, mod.rsplit(".", 1)[-1]}


def preview_edit(files: dict[str, str], edits: list[dict[str, Any]],
                 is_test: Callable[[str], bool] = lambda rel: False) -> dict[str, Any]:
    if not isinstance(edits, list) or not edits:
        return {"error": "Provide `edits`: a non-empty list of {file, content | old+new | delete}."}
    if len(edits) > MAX_EDITS:
        return {"error": f"At most {MAX_EDITS} edits per preview."}
    overlay, errors = apply_edits(files, edits)
    after = dict(files)
    for rel, text in overlay.items():
        if text is None:
            after.pop(rel, None)
        else:
            after[rel] = text
    per_file: list[dict[str, Any]] = []
    removed_names: dict[str, str] = {}
    changed_names: set[str] = set()
    syntax_errors: list[dict[str, Any]] = []
    for rel in sorted(overlay):
        before_text, after_text = files.get(rel), overlay[rel]
        entry: dict[str, Any] = {"file": rel, "status": "deleted" if after_text is None else "created" if before_text is None else "modified"}
        if not rel.endswith(".py"):
            entry["symbols"] = "unknown (non-Python file; symbol diff unsupported)"
            per_file.append(entry)
            continue
        old = python_symbols(before_text) if before_text is not None else {}
        new = python_symbols(after_text) if after_text is not None else {}
        if new is None:
            syntax_errors.append({"file": rel, "message": "edited file does not parse"})
            entry["symbols"] = "unknown (edited file does not parse)"
            per_file.append(entry)
            continue
        if old is None:
            entry["symbols"] = "unknown (original file did not parse)"
            per_file.append(entry)
            continue
        removed = sorted(set(old) - set(new))
        added = sorted(set(new) - set(old))
        changed = sorted(q for q in set(old) & set(new) if old[q]["digest"] != new[q]["digest"])
        sig_changed = [q for q in changed if old[q]["signature"] != new[q]["signature"]]
        entry.update({"removed_symbols": removed, "added_symbols": added, "changed_symbols": changed,
                      "signature_changed": sig_changed})
        for q in removed:
            removed_names[q.rsplit(".", 1)[-1]] = rel
        changed_names.update(q.rsplit(".", 1)[-1] for q in changed + removed)
        per_file.append(entry)
    # Newly broken references (heuristic): removed names still used elsewhere after the overlay.
    broken: list[dict[str, Any]] = []
    import_breaks: list[dict[str, Any]] = []
    for name, defining in sorted(removed_names.items()):
        still = python_symbols(overlay.get(defining) or "") or {}
        if any(q.rsplit(".", 1)[-1] == name for q in still):
            continue  # another definition of the same simple name remains: not provably broken
        pat = re.compile(r"\b" + re.escape(name) + r"\b")
        for rel in sorted(after):
            text = after[rel]
            if not text or name not in text or (rel in overlay and rel == defining):
                continue
            for no, line in enumerate(text.splitlines(), start=1):
                if pat.search(line):
                    broken.append({"symbol": name, "defined_in": defining, "file": rel, "line": no,
                                   "confidence": "heuristic whole-word match"})
                    if len(broken) >= MAX_REFS:
                        break
            if len(broken) >= MAX_REFS:
                break
        # precise import breaks
        mods = _module_names(defining)
        for rel in sorted(after):
            text = after[rel]
            if not rel.endswith(".py") or not text or name not in text:
                continue
            try:
                tree = ast.parse(text)
            except (SyntaxError, ValueError, RecursionError):
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module and node.module.rsplit(".", 1)[-1] in {m.rsplit(".", 1)[-1] for m in mods} \
                        and any(a.name == name for a in node.names):
                    import_breaks.append({"symbol": name, "file": rel, "line": node.lineno, "confidence": "import statement names a removed symbol"})
    # Affected tests (heuristic): tests importing an edited module or naming a changed symbol.
    edited_mods = {m for rel in overlay for m in _module_names(rel)} if overlay else set()
    tests: list[dict[str, Any]] = []
    for rel in sorted(after):
        if not is_test(rel) or rel in overlay and overlay[rel] is None:
            continue
        text = after[rel] or ""
        reasons = [f"mentions `{n}`" for n in sorted(changed_names) if re.search(r"\b" + re.escape(n) + r"\b", text)][:3]
        if any(re.search(r"\b" + re.escape(m) + r"\b", text) for m in edited_mods if m not in ("__init__", "")):
            reasons.append("references an edited module name")
        if reasons:
            tests.append({"file": rel, "reasons": reasons})
    return {
        "applied": not errors, "edit_errors": errors, "files": per_file,
        "syntax_errors": syntax_errors,
        "newly_broken_references": broken[:MAX_REFS], "newly_broken_imports": import_breaks[:MAX_REFS],
        "affected_tests": tests[:50], "written_to_disk": False,
        "label": "heuristic: reference and test matches are whole-word/module-name scans, not resolved bindings. "
                 "Non-Python files get no symbol diff (unknown). Nothing was written; run check_edit_safe after a real edit.",
    }


def fingerprint(files: dict[str, str | None]) -> str:
    h = hashlib.sha256()
    for rel in sorted(files):
        h.update(rel.encode())
        h.update(b"\0")
        h.update((files[rel] or "").encode("utf-8", "replace"))
        h.update(b"\1")
    return h.hexdigest()

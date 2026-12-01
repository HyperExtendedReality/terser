"""Regression guard: every production subprocess spawn must suppress Windows console windows."""
from __future__ import annotations

import ast
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
RUNTIME_DIR = ROOT / "runtime"
RUST_SRC_DIR = ROOT / "native" / "terser-fast" / "src"

_SUBPROCESS_FUNCS = {"Popen", "run", "call", "check_output", "check_call"}
_ALLOWED_KW_CALLS = {"no_window_kwargs", "detached_spawn_kwargs"}


def _call_has_no_window(node: ast.Call, source_lines: list[str]) -> bool:
    for kw in node.keywords:
        if kw.arg == "creationflags":
            return True
        if kw.arg is None:
            # **no_window_kwargs() or **detached_spawn_kwargs(...) or **kw
            if isinstance(kw.value, ast.Call) and isinstance(kw.value.func, ast.Name):
                if kw.value.func.id in _ALLOWED_KW_CALLS:
                    return True
            if isinstance(kw.value, ast.Name):
                # Check nearby lines for CREATE_NO_WINDOW or no_window_kwargs assignment
                start = max(0, node.lineno - 10)
                ctx = "\n".join(source_lines[start : node.lineno])
                if "CREATE_NO_WINDOW" in ctx or "no_window_kwargs" in ctx or "detached_spawn_kwargs" in ctx:
                    return True
    return False


def test_all_runtime_subprocess_spawns_hide_windows_console() -> None:
    violations: list[str] = []
    for py_file in sorted(RUNTIME_DIR.glob("*.py")):
        src = py_file.read_text(encoding="utf-8", errors="replace")
        lines = src.splitlines()
        tree = ast.parse(src, filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "subprocess"
                and func.attr in _SUBPROCESS_FUNCS
            ):
                if not _call_has_no_window(node, lines):
                    violations.append(f"{py_file.name}:{node.lineno}")
    assert not violations, f"Subprocess spawns missing no_window_kwargs/CREATE_NO_WINDOW: {violations}"


def test_all_rust_windows_spawns_set_create_no_window() -> None:
    violations: list[str] = []
    for rs_file in sorted(RUST_SRC_DIR.glob("*.rs")):
        lines = rs_file.read_text(encoding="utf-8", errors="replace").splitlines()
        for idx, line in enumerate(lines, 1):
            if "Command::new" not in line:
                continue
            # Ignore #[cfg(not(windows))] helper functions
            pre = "\n".join(lines[max(0, idx - 5) : idx])
            if "not(windows)" in pre:
                continue
            ctx = "\n".join(lines[max(0, idx - 1) : min(len(lines), idx + 45)])
            if "CREATE_NO_WINDOW" not in ctx and "0x0800_0000" not in ctx and "0x08000000" not in ctx:
                violations.append(f"{rs_file.name}:{idx}")
    assert not violations, f"Rust Command::new missing CREATE_NO_WINDOW: {violations}"

"""Pure, deterministic CPU-hot kernels with an optional Rust fast path.

Every public function returns the same result from the Rust path
(``terser-fast kernel <name>``) or from the pure-Python reference implementation in
this module.  The Rust path is used only when a ``terser-fast`` binary that
advertises the ``kernel`` subcommand is found, ``TERSER_NATIVE_KERNELS`` is not
``"0"``, and the input is large enough to amortise a process spawn (set
``TERSER_NATIVE_KERNELS=force`` to skip the size gate, e.g. in parity tests).  Any
Rust failure (missing binary, timeout, bad output) silently falls back to Python.

Kernels: split_identifier, rank_bm25, dedupe_log_lines, chunk_by_bytes,
apply_filter_pipeline, json_structure_view, critical_tokens, verify_tokens_survive,
sha256_files, tokenize_rows, fuzzy_expand.

Regex policy: filter/protect patterns use a small linear-time dialect (literals,
``. [] \\d \\w \\s \\b ^ $ ( ) (?: ) | * + ? {n,m}`` and lazy ``?`` suffix, optional
leading ``(?i)`` ASCII-only).  No backreferences or lookaround.  Both
implementations run the same Pike-VM, so matching is O(len * pattern) with no
backtracking; lines longer than ``MAX_REGEX_LINE`` chars are never regex-processed.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

__all__ = [
    "split_identifier", "rank_bm25", "dedupe_log_lines", "chunk_by_bytes",
    "apply_filter_pipeline", "json_structure_view", "critical_tokens",
    "verify_tokens_survive", "sha256_files", "tokenize_rows", "fuzzy_expand", "backend_info", "native_available",
    "last_backend", "MAX_REGEX_LINE",
]

MAX_REGEX_LINE = 4096
MAX_PROGRAM = 4000
MAX_PATTERN_CHARS = 512
MAX_JSON_DEPTH = 200
MAX_JSON_BYTES = 8 * 1024 * 1024
MAX_CRITICAL = 200

# ---------------------------------------------------------------------------
# Rust bridge
# ---------------------------------------------------------------------------

_KERNEL_NAMES = (
    "split_identifier", "rank_bm25", "dedupe_log_lines", "chunk_by_bytes",
    "apply_filter_pipeline", "json_structure_view", "critical_tokens",
    "verify_tokens_survive", "sha256_files", "tokenize_rows", "fuzzy_expand",
    "estimate_tokens",
)
_BIN_CACHE: Dict[str, Any] = {}
_LAST: Dict[str, str] = {}
_ROOT = Path(__file__).resolve().parent.parent
# Rough "worth a process spawn" thresholds (input size in bytes / items).
_MIN_BYTES = 64 * 1024
_MIN_ITEMS = 8


def _mode() -> str:
    return os.environ.get("TERSER_NATIVE_KERNELS", "").strip().lower()


def _binary_candidates() -> List[Path]:
    names = ("terser-fast.exe", "terser-fast") if os.name == "nt" else ("terser-fast",)
    out: List[Path] = []
    env = os.environ.get("TERSER_FAST_BIN")
    if env:
        out.append(Path(env))
    for base in (_ROOT / "bin", _ROOT / "native" / "terser-fast" / "target" / "release"):
        for n in names:
            out.append(base / n)
    return out


def _probe_kernels(path: Path) -> Optional[List[str]]:
    try:
        proc = subprocess.run(
            [str(path), "kernel", "ping"], input=b"{}", capture_output=True,
            timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        data = json.loads(proc.stdout.decode("utf-8", "replace"))
        if bool(data.get("ok")) and "kernels" in data:
            return [str(k) for k in data["kernels"]]
        return None
    except Exception:
        return None


def _probe(path: Path) -> bool:
    return _probe_kernels(path) is not None


def _binary() -> Optional[str]:
    """Discover (once per process) a terser-fast binary that supports ``kernel``."""
    if "bin" in _BIN_CACHE:
        return _BIN_CACHE["bin"]
    found: Optional[str] = None
    for cand in _binary_candidates():
        try:
            if cand.is_file() and _probe(cand):
                found = str(cand)
                break
        except OSError:
            continue
    _BIN_CACHE["bin"] = found
    return found


def _binary_for(name: str) -> Optional[str]:
    """First discovered binary that advertises kernel ``name`` (older binaries may lack newer ones)."""
    if "all" not in _BIN_CACHE:
        found: List[Tuple[str, List[str]]] = []
        for cand in _binary_candidates():
            try:
                if cand.is_file():
                    ks = _probe_kernels(cand)
                    if ks is not None:
                        found.append((str(cand), ks))
            except OSError:
                continue
        _BIN_CACHE["all"] = found
    for path, ks in _BIN_CACHE["all"]:
        if name in ks:
            return path
    return None


def _reset_binary_cache() -> None:
    _BIN_CACHE.clear()


def native_available() -> bool:
    return _mode() != "0" and _binary() is not None


def backend_info() -> Dict[str, Any]:
    return {"mode": _mode() or "auto", "binary": _binary() if _mode() != "0" else None,
            "kernels": list(_KERNEL_NAMES)}


def last_backend(name: str) -> Optional[str]:
    """Which backend served the most recent call of ``name`` ("rust"/"python")."""
    return _LAST.get(name)


def _rust(name: str, args: Dict[str, Any], size: int, *, items: bool = False) -> Any:
    """Return the Rust result or raise ``_NoRust``."""
    mode = _mode()
    if mode == "0":
        raise _NoRust
    if mode != "force" and size < (_MIN_ITEMS if items else _MIN_BYTES):
        raise _NoRust
    exe = _binary_for(name)
    if not exe:
        raise _NoRust
    try:
        payload = json.dumps(args).encode("utf-8")
        proc = subprocess.run(
            [exe, "kernel", name], input=payload, capture_output=True, timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            raise _NoRust
        data = json.loads(proc.stdout.decode("utf-8"))
        if not data.get("ok"):
            raise _NoRust
        return data["result"]
    except _NoRust:
        raise
    except Exception:
        raise _NoRust


class _NoRust(Exception):
    pass


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

_ASCII_WORD = re.compile(r"[A-Za-z0-9]+")
_LOWER_TABLE = {c: c + 32 for c in range(65, 91)}


def _ascii_lower(s: str) -> str:
    return s.translate(_LOWER_TABLE)


_SIGNALS = (
    "error", "fail", "exception", "traceback", "fatal", "panic", "critical",
    "denied", "warn", "assert", "segfault", "timeout", "timed out", "refused",
    "abort", "unhandled", "exit code", "err!",
)


def _is_signal(line: str) -> bool:
    low = _ascii_lower(line)
    return any(s in low for s in _SIGNALS)


def _is_word(c: str) -> bool:
    return c == "_" or ("0" <= c <= "9") or ("a" <= c <= "z") or ("A" <= c <= "Z")


def _is_digit(c: str) -> bool:
    return "0" <= c <= "9"


def _is_hex(c: str) -> bool:
    return ("0" <= c <= "9") or ("a" <= c <= "f") or ("A" <= c <= "F")


def _is_alpha_ascii(c: str) -> bool:
    return ("a" <= c <= "z") or ("A" <= c <= "Z")


# ---------------------------------------------------------------------------
# split_identifier
# ---------------------------------------------------------------------------

def _py_split_identifier(name: str) -> List[str]:
    # classes: U upper, L other alphabetic (lower/caseless), D ASCII digit, else separator
    def cls(ch: str) -> str:
        if _is_digit(ch):
            return "D"
        if ch.isalpha():
            return "U" if ch.isupper() else "L"
        return "-"

    out: List[str] = []
    cur: List[str] = []
    classes = [cls(ch) for ch in name]
    n = len(name)
    for i, ch in enumerate(name):
        c = classes[i]
        if c == "-":
            if cur:
                out.append("".join(cur))
                cur = []
            continue
        if cur:
            p = classes[i - 1]
            split = False
            if (p == "D") != (c == "D"):
                split = True
            elif p == "L" and c == "U":
                split = True
            elif p == "U" and c == "U" and i + 1 < n and classes[i + 1] == "L":
                split = True
            if split:
                out.append("".join(cur))
                cur = []
        cur.append(ch)
    if cur:
        out.append("".join(cur))
    return [t.lower() for t in out]


def split_identifier(name: str) -> List[str]:
    return _py_split_identifier(name)


# ---------------------------------------------------------------------------
# rank_bm25
# ---------------------------------------------------------------------------

def _py_rank_bm25(query_tokens: Sequence[str], docs: Sequence[Sequence[str]],
                  k1: float, b: float) -> List[float]:
    n = len(docs)
    if n == 0:
        return []
    seen = set()
    q: List[str] = []
    for t in query_tokens:
        if t not in seen:
            seen.add(t)
            q.append(t)
    lens = [len(d) for d in docs]
    avgdl = sum(lens) / n
    if avgdl <= 0:
        avgdl = 1.0
    qset = set(q)
    tfs: List[Dict[str, int]] = []
    df: Dict[str, int] = {t: 0 for t in q}
    for d in docs:
        tf: Dict[str, int] = {}
        for tok in d:
            if tok in qset:
                tf[tok] = tf.get(tok, 0) + 1
        tfs.append(tf)
        for tok in tf:
            df[tok] += 1
    idf = {t: math.log(1.0 + (n - df[t] + 0.5) / (df[t] + 0.5)) for t in q}
    scores: List[float] = []
    for i in range(n):
        s = 0.0
        tf = tfs[i]
        norm = k1 * (1.0 - b + b * lens[i] / avgdl)
        for t in q:
            f = tf.get(t)
            if f:
                s += idf[t] * (f * (k1 + 1.0)) / (f + norm)
        scores.append(s)
    return scores


def rank_bm25(query_tokens: List[str], docs: List[List[str]], k1: float = 1.2,
              b: float = 0.75) -> List[float]:
    total = sum(len(d) for d in docs)
    try:
        res = _rust("rank_bm25", {"query_tokens": list(query_tokens), "docs": docs,
                                  "k1": k1, "b": b}, total * 8)
        _LAST["rank_bm25"] = "rust"
        return [float(x) for x in res]
    except _NoRust:
        _LAST["rank_bm25"] = "python"
        return _py_rank_bm25(query_tokens, docs, k1, b)


# ---------------------------------------------------------------------------
# Safe linear-time regex (Pike VM), mirrored in native/terser-fast/src/kernels.rs
# ---------------------------------------------------------------------------

class RegexError(ValueError):
    pass


_MAXCP = 0x10FFFF
_DIGIT = [(48, 57)]
_WORD = [(48, 57), (65, 90), (95, 95), (97, 122)]
_SPACE = [(9, 13), (32, 32)]


def _complement(ranges: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    rs = sorted(ranges)
    out: List[Tuple[int, int]] = []
    nxt = 0
    for lo, hi in rs:
        if lo > nxt:
            out.append((nxt, lo - 1))
        nxt = max(nxt, hi + 1)
    if nxt <= _MAXCP:
        out.append((nxt, _MAXCP))
    return out


class _Parser:
    def __init__(self, pat: str) -> None:
        self.p = pat
        self.i = 0
        self.icase = False

    def parse(self) -> Any:
        if len(self.p) > MAX_PATTERN_CHARS:
            raise RegexError("pattern too long")
        if self.p.startswith("(?i)"):
            self.icase = True
            self.i = 4
        node = self.alt()
        if self.i != len(self.p):
            raise RegexError("unbalanced )")
        return node

    def peek(self) -> Optional[str]:
        return self.p[self.i] if self.i < len(self.p) else None

    def alt(self) -> Any:
        branches = [self.concat()]
        while self.peek() == "|":
            self.i += 1
            branches.append(self.concat())
        return branches[0] if len(branches) == 1 else ("alt", branches)

    def concat(self) -> Any:
        items = []
        while True:
            c = self.peek()
            if c is None or c == "|" or c == ")":
                break
            items.append(self.repeat())
        if not items:
            return ("empty",)
        return items[0] if len(items) == 1 else ("cat", items)

    def repeat(self) -> Any:
        atom = self.atom()
        while True:
            c = self.peek()
            if c == "*":
                lo, hi = 0, None
            elif c == "+":
                lo, hi = 1, None
            elif c == "?":
                lo, hi = 0, 1
            elif c == "{":
                q = self.try_braces()
                if q is None:
                    break
                lo, hi = q
                greedy = True
                if self.peek() == "?":
                    self.i += 1
                    greedy = False
                if hi is not None and hi < lo:
                    raise RegexError("bad repeat range")
                atom = ("rep", atom, lo, hi, greedy)
                continue
            else:
                break
            self.i += 1
            greedy = True
            if self.peek() == "?":
                self.i += 1
                greedy = False
            atom = ("rep", atom, lo, hi, greedy)
        return atom

    def try_braces(self) -> Optional[Tuple[int, Optional[int]]]:
        j = self.i + 1
        p = self.p
        k = j
        while k < len(p) and _is_digit(p[k]):
            k += 1
        if k == j:
            return None
        lo = int(p[j:k])
        hi: Optional[int]
        if k < len(p) and p[k] == "}":
            self.i = k + 1
            return lo, lo
        if k < len(p) and p[k] == ",":
            k2 = k + 1
            m = k2
            while m < len(p) and _is_digit(p[m]):
                m += 1
            if m < len(p) and p[m] == "}":
                hi = int(p[k2:m]) if m > k2 else None
                self.i = m + 1
                if lo > 1000 or (hi is not None and hi > 1000):
                    raise RegexError("repeat too large")
                return lo, hi
        return None

    def atom(self) -> Any:
        c = self.p[self.i]
        self.i += 1
        if c == "(":
            if self.p.startswith("?:", self.i):
                self.i += 2
            elif self.peek() == "?":
                raise RegexError("unsupported group")
            node = self.alt()
            if self.peek() != ")":
                raise RegexError("unbalanced (")
            self.i += 1
            return node
        if c == "[":
            return self.cls()
        if c == ".":
            return ("any",)
        if c == "^":
            return ("assert", "bol")
        if c == "$":
            return ("assert", "eol")
        if c == "\\":
            return self.escape(False)
        if c in "*+?":
            raise RegexError("nothing to repeat")
        return self.lit(c)

    def lit(self, c: str) -> Any:
        if self.icase and _is_alpha_ascii(c):
            lo = ord(c.lower())
            up = ord(c.upper())
            return ("set", False, [(up, up), (lo, lo)])
        return ("char", c)

    def escape(self, in_class: bool) -> Any:
        if self.i >= len(self.p):
            raise RegexError("trailing backslash")
        c = self.p[self.i]
        self.i += 1
        table = {"d": (_DIGIT, False), "D": (_DIGIT, True), "w": (_WORD, False),
                 "W": (_WORD, True), "s": (_SPACE, False), "S": (_SPACE, True)}
        if c in table:
            r, neg = table[c]
            if in_class:
                return ("ranges", _complement(r) if neg else list(r))
            return ("set", neg, list(r))
        if c == "b" and not in_class:
            return ("assert", "wordb")
        simple = {"n": "\n", "t": "\t", "r": "\r", "f": "\f", "v": "\v"}
        if c in simple:
            return ("char", simple[c]) if not in_class else ("lit", simple[c])
        if _is_word(c):
            raise RegexError("unsupported escape")
        return ("char", c) if not in_class else ("lit", c)

    def cls(self) -> Any:
        neg = False
        if self.peek() == "^":
            neg = True
            self.i += 1
        ranges: List[Tuple[int, int]] = []
        first = True
        while True:
            c = self.peek()
            if c is None:
                raise RegexError("unterminated class")
            if c == "]" and not first:
                self.i += 1
                break
            first = False
            self.i += 1
            if c == "\\":
                e = self.escape(True)
                if e[0] == "ranges":
                    ranges.extend(e[1])
                    continue
                lo_c = e[1]
            else:
                lo_c = c
            # range?
            if (self.peek() == "-" and self.i + 1 < len(self.p) and self.p[self.i + 1] != "]"):
                self.i += 1
                hc = self.p[self.i]
                self.i += 1
                if hc == "\\":
                    e = self.escape(True)
                    if e[0] == "ranges":
                        raise RegexError("bad range")
                    hc = e[1]
                if ord(hc) < ord(lo_c):
                    raise RegexError("bad range")
                ranges.append((ord(lo_c), ord(hc)))
            else:
                ranges.append((ord(lo_c), ord(lo_c)))
        if self.icase:
            extra = []
            for lo, hi in ranges:
                for a, z, delta in ((65, 90, 32), (97, 122, -32)):
                    l2, h2 = max(lo, a), min(hi, z)
                    if l2 <= h2:
                        extra.append((l2 + delta, h2 + delta))
            ranges.extend(extra)
        return ("set", neg, ranges)


class _Prog:
    __slots__ = ("ins",)

    def __init__(self) -> None:
        self.ins: List[Tuple[Any, ...]] = []


def _emit(node: Any, prog: _Prog) -> None:
    ins = prog.ins
    if len(ins) > MAX_PROGRAM:
        raise RegexError("program too large")
    kind = node[0]
    if kind == "char":
        ins.append(("char", node[1]))
    elif kind == "any":
        ins.append(("any",))
    elif kind == "set":
        ins.append(("set", node[1], node[2]))
    elif kind == "assert":
        ins.append(("assert", node[1]))
    elif kind == "empty":
        pass
    elif kind == "cat":
        for sub in node[1]:
            _emit(sub, prog)
    elif kind == "alt":
        branches = node[1]
        jumps = []
        for idx, br in enumerate(branches):
            if idx < len(branches) - 1:
                split = len(ins)
                ins.append(("split", 0, 0))
                _emit(br, prog)
                jumps.append(len(ins))
                ins.append(("jmp", 0))
                ins[split] = ("split", split + 1, len(ins))
            else:
                _emit(br, prog)
        for j in jumps:
            ins[j] = ("jmp", len(ins))
    elif kind == "rep":
        _, sub, lo, hi, greedy = node
        for _ in range(lo):
            _emit(sub, prog)
        if hi is None:
            # star loop
            split = len(ins)
            ins.append(("split", 0, 0))
            _emit(sub, prog)
            ins.append(("jmp", split))
            end = len(ins)
            ins[split] = ("split", split + 1, end) if greedy else ("split", end, split + 1)
        else:
            splits = []
            for _ in range(hi - lo):
                splits.append(len(ins))
                ins.append(("split", 0, 0))
                _emit(sub, prog)
            end = len(ins)
            for s in splits:
                ins[s] = ("split", s + 1, end) if greedy else ("split", end, s + 1)
    else:  # pragma: no cover
        raise RegexError("internal")
    if len(ins) > MAX_PROGRAM:
        raise RegexError("program too large")


class SafeRegex:
    """Linear-time regex (Pike VM, leftmost-first, greedy/lazy). Raises RegexError."""

    def __init__(self, pattern: str) -> None:
        node = _Parser(pattern).parse()
        prog = _Prog()
        _emit(node, prog)
        prog.ins.append(("match",))
        self.prog = prog.ins

    def _add(self, lst: List[Tuple[int, int]], seen: set, pc: int, start: int,
             chars: str, pos: int) -> None:
        prog = self.prog
        stack = [pc]
        n = len(chars)
        while stack:
            pc = stack.pop()
            if pc in seen:
                continue
            seen.add(pc)
            ins = prog[pc]
            op = ins[0]
            if op == "jmp":
                stack.append(ins[1])
            elif op == "split":
                stack.append(ins[2])
                stack.append(ins[1])
            elif op == "assert":
                k = ins[1]
                if k == "bol":
                    ok = pos == 0
                elif k == "eol":
                    ok = pos == n
                else:
                    a = pos > 0 and _is_word(chars[pos - 1])
                    b = pos < n and _is_word(chars[pos])
                    ok = a != b
                if ok:
                    stack.append(pc + 1)
            else:
                lst.append((pc, start))

    def search(self, chars: str, begin: int = 0) -> Optional[Tuple[int, int]]:
        prog = self.prog
        n = len(chars)
        matched: Optional[Tuple[int, int]] = None
        clist: List[Tuple[int, int]] = []
        seen: set = set()
        pos = begin
        while True:
            if matched is None:
                self._add(clist, seen, 0, pos, chars, pos)
            if not clist and (matched is not None or pos >= n):
                break
            nlist: List[Tuple[int, int]] = []
            nseen: set = set()
            c = chars[pos] if pos < n else None
            for pc, s in clist:
                ins = prog[pc]
                op = ins[0]
                if op == "match":
                    matched = (s, pos)
                    break
                if c is None:
                    continue
                if op == "char":
                    ok = c == ins[1]
                elif op == "any":
                    ok = c != "\n"
                else:  # set
                    o = ord(c)
                    inside = False
                    for lo, hi in ins[2]:
                        if lo <= o <= hi:
                            inside = True
                            break
                    ok = inside != ins[1]
                if ok:
                    self._add(nlist, nseen, pc + 1, s, chars, pos + 1)
            clist, seen = nlist, nseen
            if pos >= n:
                break
            pos += 1
        return matched

    def is_match(self, line: str) -> bool:
        if len(line) > MAX_REGEX_LINE:
            return False
        return self.search(line) is not None

    def replace_all(self, line: str, repl: str) -> str:
        n = len(line)
        out: List[str] = []
        last = 0
        i = 0
        while i <= n:
            m = self.search(line, i)
            if m is None:
                break
            s, e = m
            out.append(line[last:s])
            out.append(repl)
            if e == s:
                if s < n:
                    out.append(line[s])
                last = s + 1
                i = s + 1
            else:
                last = e
                i = e
        out.append(line[last:] if last <= n else "")
        return "".join(out)


def _compile(pattern: str) -> Optional[SafeRegex]:
    try:
        return SafeRegex(pattern)
    except RegexError:
        return None


# ---------------------------------------------------------------------------
# dedupe_log_lines
# ---------------------------------------------------------------------------

def _digits_at(cs: Sequence[str], i: int, n: int) -> bool:
    return all(i + k < len(cs) and _is_digit(cs[i + k]) for k in range(n))


def _timestamp_len(cs: Sequence[str], i: int) -> int:
    """Length of an ISO-ish timestamp at i, or 0."""
    L = len(cs)
    if not (_digits_at(cs, i, 4) and i + 4 < L and cs[i + 4] == "-"
            and _digits_at(cs, i + 5, 2) and i + 7 < L and cs[i + 7] == "-"
            and _digits_at(cs, i + 8, 2)):
        return 0
    j = i + 10
    if j < L and cs[j] in "T ":
        if _digits_at(cs, j + 1, 2) and j + 3 < L and cs[j + 3] == ":" and \
                _digits_at(cs, j + 4, 2) and j + 6 < L and cs[j + 6] == ":" and _digits_at(cs, j + 7, 2):
            j += 9
            if j < L and cs[j] in ".,":
                k = j + 1
                while k < L and _is_digit(cs[k]):
                    k += 1
                if k > j + 1:
                    j = k
            if j < L and cs[j] == "Z":
                j += 1
            elif j < L and cs[j] in "+-" and _digits_at(cs, j + 1, 2):
                k = j + 3
                if k < L and cs[k] == ":":
                    k += 1
                if _digits_at(cs, k, 2):
                    j = k + 2
    return j - i


def _uuid_len(cs: Sequence[str], i: int) -> int:
    groups = (8, 4, 4, 4, 12)
    j = i
    for gi, g in enumerate(groups):
        for _ in range(g):
            if j >= len(cs) or not _is_hex(cs[j]):
                return 0
            j += 1
        if gi < 4:
            if j >= len(cs) or cs[j] != "-":
                return 0
            j += 1
    if j < len(cs) and _is_word(cs[j]):
        return 0
    return j - i


def _path_len(cs: Sequence[str], i: int) -> int:
    """A whitespace-delimited run that looks like a filesystem path (>=2 separators)."""
    L = len(cs)
    c = cs[i]
    ok = False
    if c == "/":
        ok = True
    elif _is_alpha_ascii(c) and i + 2 < L and cs[i + 1] == ":" and cs[i + 2] in "\\/":
        ok = True
    elif c == "." and i + 1 < L and (cs[i + 1] == "/" or (cs[i + 1] == "." and i + 2 < L and cs[i + 2] == "/")):
        ok = True
    if not ok:
        return 0
    j = i
    seps = 0
    while j < L and not cs[j].isspace():
        if cs[j] in "/\\":
            seps += 1
        j += 1
    return (j - i) if seps >= 2 else 0


def _normalize_line(line: str) -> str:
    cs = list(line)
    L = len(cs)
    out: List[str] = []
    i = 0
    while i < L:
        boundary = i == 0 or not _is_word(cs[i - 1])
        c = cs[i]
        if boundary and _is_digit(c):
            n = _timestamp_len(cs, i)
            if n:
                out.append("<TS>")
                i += n
                continue
        if boundary and _is_hex(c):
            n = _uuid_len(cs, i)
            if n:
                out.append("<UUID>")
                i += n
                continue
        if boundary and (c in "/." or _is_alpha_ascii(c)):
            n = _path_len(cs, i)
            if n:
                out.append("<PATH>")
                i += n
                continue
        if boundary and _is_word(c):
            j = i
            while j < L and _is_word(cs[j]):
                j += 1
            tok = cs[i:j]
            t = "".join(tok)
            if all(_is_digit(x) for x in tok) and len(tok) >= 4:
                out.append("<N>")
            elif len(tok) > 2 and tok[0] == "0" and tok[1] in "xX" and all(_is_hex(x) for x in tok[2:]):
                out.append("<HEX>")
            elif len(tok) >= 8 and all(_is_hex(x) for x in tok):
                out.append("<HEX>")
            else:
                out.append(t)
            i = j
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _py_dedupe_log_lines(text: str, min_repeats: int,
                         protect_pattern: Optional[str]) -> Tuple[str, Dict[str, Any]]:
    min_repeats = max(2, int(min_repeats))
    rx = _compile(protect_pattern) if protect_pattern else None
    lines = text.split("\n")
    protected_count = 0
    keys: List[Optional[str]] = []
    groups: Dict[str, List[int]] = {}
    for idx, line in enumerate(lines):
        if not line.strip() or _is_signal(line) or (rx is not None and rx.is_match(line)):
            keys.append(None)
            if line.strip():
                protected_count += 1
            continue
        k = _normalize_line(line)
        keys.append(k)
        g = groups.get(k)
        if g is None:
            groups[k] = [idx, 1, idx]
        else:
            g[1] += 1
            g[2] = idx
    collapsed = {k: g for k, g in groups.items() if g[1] >= min_repeats}
    stats = {
        "lines_in": len(lines), "min_repeats": min_repeats, "protected_lines": protected_count,
        "groups": len(collapsed), "lines_removed": 0, "lossy": False,
        "bad_protect_pattern": bool(protect_pattern) and rx is None,
    }
    if not collapsed:
        stats["lines_out"] = len(lines)
        return text, stats
    out: List[str] = []
    removed = 0
    for idx, line in enumerate(lines):
        k = keys[idx]
        if k is None or k not in collapsed:
            out.append(line)
            continue
        g = collapsed[k]
        if g[0] == idx:
            out.append("%s [x%d, last seen line %d]" % (line, g[1], g[2] + 1))
        else:
            removed += 1
    stats["lines_removed"] = removed
    stats["lossy"] = removed > 0
    stats["lines_out"] = len(out)
    return "\n".join(out), stats


def dedupe_log_lines(text: str, min_repeats: int = 2,
                     protect_pattern: Optional[str] = None) -> Tuple[str, Dict[str, Any]]:
    try:
        res = _rust("dedupe_log_lines", {"text": text, "min_repeats": min_repeats,
                                         "protect_pattern": protect_pattern}, len(text))
        _LAST["dedupe_log_lines"] = "rust"
        return res[0], res[1]
    except _NoRust:
        _LAST["dedupe_log_lines"] = "python"
        return _py_dedupe_log_lines(text, min_repeats, protect_pattern)


# ---------------------------------------------------------------------------
# chunk_by_bytes
# ---------------------------------------------------------------------------

def _py_chunk_by_bytes(text: str, max_lines: int, max_bytes: int) -> List[Dict[str, Any]]:
    max_lines = max(1, int(max_lines))
    max_bytes = max(1, int(max_bytes))
    if not text:
        return []
    raw_lines = text.split("\n")
    lines = [l + "\n" for l in raw_lines[:-1]]
    if raw_lines[-1] != "":
        lines.append(raw_lines[-1])
    chunks: List[Dict[str, Any]] = []
    cur: List[str] = []
    cur_bytes = 0
    cur_start_line = 1
    cur_byte_start = 0
    offset = 0

    def flush(end_line: int) -> None:
        nonlocal cur, cur_bytes, cur_byte_start
        if not cur:
            return
        chunks.append({"start_line": cur_start_line, "end_line": end_line,
                       "byte_start": cur_byte_start, "byte_end": cur_byte_start + cur_bytes,
                       "text": "".join(cur)})
        cur = []
        cur_byte_start += cur_bytes
        cur_bytes = 0

    for ln, line in enumerate(lines, start=1):
        lb = len(line.encode("utf-8", "surrogatepass"))
        if lb > max_bytes:
            flush(ln - 1)
            piece: List[str] = []
            pb = 0
            for ch in line:
                cb = len(ch.encode("utf-8", "surrogatepass"))
                if piece and pb + cb > max_bytes:
                    chunks.append({"start_line": ln, "end_line": ln, "byte_start": offset,
                                   "byte_end": offset + pb, "text": "".join(piece)})
                    offset += pb
                    piece, pb = [], 0
                piece.append(ch)
                pb += cb
            if piece:
                chunks.append({"start_line": ln, "end_line": ln, "byte_start": offset,
                               "byte_end": offset + pb, "text": "".join(piece)})
                offset += pb
            cur_byte_start = offset
            cur_start_line = ln + 1
            continue
        if cur and (len(cur) >= max_lines or cur_bytes + lb > max_bytes):
            flush(ln - 1)
            cur_start_line = ln
        if not cur:
            cur_start_line = ln
        cur.append(line)
        cur_bytes += lb
        offset += lb
    flush(len(lines) if lines else 0)
    return chunks


def chunk_by_bytes(text: str, max_lines: int, max_bytes: int) -> List[Dict[str, Any]]:
    try:
        res = _rust("chunk_by_bytes", {"text": text, "max_lines": max_lines,
                                       "max_bytes": max_bytes}, len(text))
        _LAST["chunk_by_bytes"] = "rust"
        return res
    except _NoRust:
        _LAST["chunk_by_bytes"] = "python"
        return _py_chunk_by_bytes(text, max_lines, max_bytes)


# ---------------------------------------------------------------------------
# apply_filter_pipeline
# ---------------------------------------------------------------------------

def _as_list(v: Any) -> List[Any]:
    if v is None:
        return []
    return list(v) if isinstance(v, (list, tuple)) else [v]


def _as_int(v: Any) -> Optional[int]:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return max(0, v)
    if isinstance(v, float) and v == v:
        return max(0, int(v))
    return None


def _py_apply_filter_pipeline(text: str, spec: Dict[str, Any],
                              exit_code: Optional[int]) -> Tuple[str, Dict[str, Any]]:
    info: Dict[str, Any] = {"short_circuited": False, "applied": [], "bad_regex": [],
                            "regex_skipped_long": 0, "omitted_lines": 0, "truncated_lines": 0}
    lines = text.split("\n")
    info["lines_in"] = len(lines)

    # 1. regex replace (per line, linear-time)
    for rule in _as_list(spec.get("replace")):
        if not isinstance(rule, dict):
            continue
        pat = rule.get("pattern")
        rx = _compile(pat) if isinstance(pat, str) else None
        if rx is None:
            info["bad_regex"].append(pat if isinstance(pat, str) else "")
            continue
        repl = rule.get("replacement", "")
        repl = repl if isinstance(repl, str) else ""
        changed = False
        for i, line in enumerate(lines):
            if _is_signal(line):
                continue
            if len(line) > MAX_REGEX_LINE:
                info["regex_skipped_long"] += 1
                continue
            new = rx.replace_all(line, repl)
            if new != line:
                lines[i] = new
                changed = True
        if changed:
            info["applied"].append("replace:" + pat)

    # 2. guarded short-circuit
    sc = spec.get("short_circuit")
    for rule in _as_list(sc):
        if not isinstance(rule, dict):
            continue
        pat = rule.get("match")
        rx = _compile(pat) if isinstance(pat, str) else None
        if rx is None:
            info["bad_regex"].append(pat if isinstance(pat, str) else "")
            continue
        if exit_code != 0:           # nonzero or unknown exit: never short-circuit
            info["short_circuit_blocked"] = "exit_code"
            break
        if any(_is_signal(l) for l in lines):
            info["short_circuit_blocked"] = "signal"
            break
        blocked = False
        for upat in _as_list(rule.get("unless")) + _as_list(spec.get("unless")):
            urx = _compile(upat) if isinstance(upat, str) else None
            if urx is None:
                info["bad_regex"].append(upat if isinstance(upat, str) else "")
                blocked = True  # an unusable guard fails closed
                continue
            if any(urx.is_match(l) for l in lines):
                blocked = True
        if blocked:
            info["short_circuit_blocked"] = "unless"
            continue
        if any(rx.is_match(l) for l in lines):
            msg = rule.get("message")
            info["short_circuited"] = True
            info["applied"].append("short_circuit:" + pat)
            info["lines_out"] = 1
            return (msg if isinstance(msg, str) else ""), info

    # 3. line truncation
    mlc = _as_int(spec.get("max_line_chars"))
    if mlc is not None and mlc > 0:
        for i, line in enumerate(lines):
            if len(line) > mlc and not _is_signal(line):
                lines[i] = "%s...[+%d chars]" % (line[:mlc], len(line) - mlc)
                info["truncated_lines"] += 1

    # 4. head / tail / max lines (signal lines in the omitted region survive)
    head = _as_int(spec.get("head_lines"))
    tail = _as_int(spec.get("tail_lines"))
    mx = _as_int(spec.get("max_lines"))
    if head is None and tail is None and mx is not None:
        head = mx
    if head is not None or tail is not None:
        h = head or 0
        t = tail or 0
        n = len(lines)
        if h + t < n:
            mid = lines[h:n - t]
            kept_sig = [l for l in mid if _is_signal(l)]
            dropped = len(mid) - len(kept_sig)
            marker = "[... %d lines omitted ...]" % dropped
            lines = lines[:h] + [marker] + kept_sig + (lines[n - t:] if t else [])
            info["omitted_lines"] = dropped
            info["applied"].append("head_tail")
    out = "\n".join(lines)

    # 5. on_empty
    oe = spec.get("on_empty")
    if isinstance(oe, str) and not out.strip():
        out = oe
        info["applied"].append("on_empty")
    info["lines_out"] = out.count("\n") + 1 if out else 0
    return out, info


def apply_filter_pipeline(text: str, spec: Dict[str, Any],
                          exit_code: Optional[int]) -> Tuple[str, Dict[str, Any]]:
    try:
        res = _rust("apply_filter_pipeline", {"text": text, "spec": spec,
                                              "exit_code": exit_code}, len(text))
        _LAST["apply_filter_pipeline"] = "rust"
        return res[0], res[1]
    except _NoRust:
        _LAST["apply_filter_pipeline"] = "python"
        return _py_apply_filter_pipeline(text, spec, exit_code)


# ---------------------------------------------------------------------------
# json_structure_view
# ---------------------------------------------------------------------------

def _json_str(s: str) -> str:
    out = ['"']
    for ch in s:
        o = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\f":
            out.append("\\f")
        elif o < 0x20:
            out.append("\\u%04x" % o)
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _tname(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    return "object"


class _Obj(list):
    """Ordered JSON object: a list of (key, value) pairs."""


def _depth_ok(v: Any, d: int = 0) -> bool:
    stack = [(v, 1)]
    while stack:
        x, dep = stack.pop()
        if dep > MAX_JSON_DEPTH:
            return False
        if isinstance(x, _Obj):
            stack.extend((val, dep + 1) for _, val in x)
        elif isinstance(x, list):
            stack.extend((val, dep + 1) for val in x)
    return True


def _summary(v: Any) -> str:
    if isinstance(v, _Obj):
        return "object(%d keys)" % len(v)
    if isinstance(v, list):
        n = len(v)
        if n == 0:
            return "array(0)"
        ts = {("object" if isinstance(x, _Obj) else _tname(x)) for x in v}
        return "array(%d) of %s" % (n, next(iter(ts)) if len(ts) == 1 else "mixed")
    return _tname(v)


def _children(v: Any, level: int, depth: int, max_depth: int, max_items: int,
              out: List[str]) -> None:
    ind = "  " * level
    is_container = isinstance(v, _Obj) or isinstance(v, list)
    if not is_container:
        return
    if (isinstance(v, _Obj) and not v) or (isinstance(v, list) and not v):
        return
    if depth >= max_depth:
        out.append(ind + "...")
        return
    if isinstance(v, _Obj):
        for k, val in v[:max_items]:
            out.append("%s%s: %s" % (ind, _json_str(k), _summary(val)))
            _children(val, level + 1, depth + 1, max_depth, max_items, out)
        if len(v) > max_items:
            out.append("%s... +%d more keys" % (ind, len(v) - max_items))
    else:
        first = v[0]
        out.append("%s[*]: %s" % (ind, _summary(first)))
        _children(first, level + 1, depth + 1, max_depth, max_items, out)


def _py_json_structure_view(text: str, max_depth: int, max_items: int) -> Optional[str]:
    if len(text) > MAX_JSON_BYTES:
        return None

    def bad_const(_c: str) -> Any:
        raise ValueError("non-standard constant")

    try:
        root = json.loads(text, object_pairs_hook=_Obj, parse_constant=bad_const)
    except (ValueError, RecursionError):
        return None
    if not (isinstance(root, _Obj) or isinstance(root, list)):
        return None
    if not _depth_ok(root):
        return None
    out = [_summary(root)]
    _children(root, 1, 0, max(0, int(max_depth)), max(1, int(max_items)), out)
    return "\n".join(out)


def json_structure_view(text: str, max_depth: int = 6, max_items: int = 8) -> Optional[str]:
    try:
        res = _rust("json_structure_view", {"text": text, "max_depth": max_depth,
                                            "max_items": max_items}, len(text))
        _LAST["json_structure_view"] = "rust"
        return res
    except _NoRust:
        _LAST["json_structure_view"] = "python"
        return _py_json_structure_view(text, max_depth, max_items)


# ---------------------------------------------------------------------------
# critical_tokens / verify_tokens_survive
# ---------------------------------------------------------------------------

_KV_STOP = " \t\r\n,;)]}\"'"


def _scan_critical(text: str) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    index: Dict[Tuple[str, str, str], int] = {}

    def add(kind: str, value: str, label: str, line_no: int, literal: str) -> None:
        key = (kind, value, label)
        pos = index.get(key)
        if pos is not None:
            found[pos]["count"] += 1
            return
        if len(found) >= MAX_CRITICAL:
            return
        index[key] = len(found)
        found.append({"kind": kind, "value": value, "label": label, "line": line_no,
                      "count": 1, "literal": literal})

    for line_no, line in enumerate(text.split("\n"), start=1):
        if len(line) > 20000:
            line = line[:20000]
        cs = line
        L = len(cs)
        i = 0
        while i < L:
            c = cs[i]
            prev_word = i > 0 and _is_word(cs[i - 1])
            # key=value
            if (_is_alpha_ascii(c) or c == "_") and not prev_word:
                j = i
                while j < L and (_is_word(cs[j]) or cs[j] in ".-"):
                    j += 1
                if j < L and cs[j] == "=" and j + 1 < L and cs[j + 1] not in _KV_STOP:
                    k = j + 1
                    while k < L and cs[k] not in _KV_STOP:
                        k += 1
                    val = cs[j + 1:k].rstrip(".")
                    if val:
                        label = cs[i:j]
                        add("kv", val, label, line_no, label + "=" + val)
                        i = j + 1 + len(val)
                        continue
            if _is_word(c) and not prev_word:
                j = i
                while j < L and _is_word(cs[j]):
                    j += 1
                tok = cs[i:j]
                if (7 <= len(tok) <= 64 and all(_is_hex(x) for x in tok)
                        and any(_is_digit(x) for x in tok)
                        and any(x in "abcdefABCDEF" for x in tok)):
                    add("hash", tok, "", line_no, tok)
                    i = j
                    continue
                if _is_digit(c) and not (i > 1 and cs[i - 1] == "." and _is_word(cs[i - 2])):
                    k = i
                    while k < L and _is_digit(cs[k]):
                        k += 1
                    dotted = False
                    while k + 1 < L and cs[k] == "." and _is_digit(cs[k + 1]):
                        dotted = True
                        k += 1
                        while k < L and _is_digit(cs[k]):
                            k += 1
                    end = k
                    m = end
                    while m < L and m - end < 4 and _is_alpha_ascii(cs[m]):
                        m += 1
                    if m < L and cs[m] == "%" and m == end:
                        m += 1
                    ok = not (m < L and (_is_word(cs[m]) or (cs[m] == "." and m + 1 < L and _is_digit(cs[m + 1]))))
                    if ok:
                        lit = cs[i:m]
                        digits_len = end - i
                        label = _label_before(cs, i)
                        neg = i > 0 and cs[i - 1] == "-" and not (i > 1 and _is_word(cs[i - 2]))
                        value = ("-" + lit) if neg else lit
                        if digits_len >= 2 or dotted or label:
                            add("number", value, label, line_no, value)
                        i = m
                        continue
                i = j
                continue
            i += 1
    return found


def _label_before(cs: str, i: int) -> str:
    j = i
    if j > 0 and cs[j - 1] == "-":
        j -= 1
    k = j
    seen_sep = False
    while k > 0 and cs[k - 1] in ": ":
        k -= 1
        seen_sep = True
    if not seen_sep:
        return ""
    e = k
    while k > 0 and _is_word(cs[k - 1]):
        k -= 1
    word = cs[k:e]
    if not word or word[0].isdigit():
        return ""
    return word


def critical_tokens(text: str) -> List[Dict[str, Any]]:
    try:
        res = _rust("critical_tokens", {"text": text}, len(text))
        _LAST["critical_tokens"] = "rust"
        return res
    except _NoRust:
        _LAST["critical_tokens"] = "python"
        return _scan_critical(text)


def _contains_word(hay: str, needle: str) -> bool:
    if not needle:
        return True
    start = 0
    nl = len(needle)
    while True:
        p = hay.find(needle, start)
        if p < 0:
            return False
        before = p > 0 and _is_word(hay[p - 1]) and _is_word(needle[0])
        after = p + nl < len(hay) and _is_word(hay[p + nl]) and _is_word(needle[-1])
        if not before and not after:
            return True
        start = p + 1


def _py_verify(original: str, compressed: str, archive_ref: Optional[str]) -> Dict[str, Any]:
    toks = _scan_critical(original)
    missing: List[Dict[str, Any]] = []
    for t in toks:
        if t["kind"] == "kv":
            present = t["literal"] in compressed
        else:
            present = _contains_word(compressed, t["value"])
        if not present:
            missing.append(t)
    covered = bool(missing) and bool(archive_ref) and archive_ref in compressed
    ok = not missing or covered
    return {"ok": ok, "total": len(toks), "survived": len(toks) - len(missing),
            "missing": missing[:50], "missing_count": len(missing),
            "archive_covered": covered, "passthrough_recommended": not ok}


def verify_tokens_survive(original: str, compressed: str,
                          archive_ref: Optional[str] = None) -> Dict[str, Any]:
    try:
        res = _rust("verify_tokens_survive", {"original": original, "compressed": compressed,
                                              "archive_ref": archive_ref},
                    len(original) + len(compressed))
        _LAST["verify_tokens_survive"] = "rust"
        return res
    except _NoRust:
        _LAST["verify_tokens_survive"] = "python"
        return _py_verify(original, compressed, archive_ref)


# ---------------------------------------------------------------------------
# sha256_files
# ---------------------------------------------------------------------------

def _py_sha256_one(path: str) -> Optional[str]:
    try:
        if not os.path.isfile(path):
            return None
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            while True:
                buf = fh.read(1 << 20)
                if not buf:
                    break
                h.update(buf)
        return h.hexdigest()
    except OSError:
        return None


def sha256_files(paths: List[str]) -> List[Optional[str]]:
    paths = [str(p) for p in paths]
    try:
        res = _rust("sha256_files", {"paths": paths}, len(paths), items=True)
        _LAST["sha256_files"] = "rust"
        return list(res)
    except _NoRust:
        _LAST["sha256_files"] = "python"
        if len(paths) < 4:
            return [_py_sha256_one(p) for p in paths]
        with ThreadPoolExecutor(max_workers=min(8, len(paths))) as pool:
            return list(pool.map(_py_sha256_one, paths))


# ---------------------------------------------------------------------------
# tokenize_rows / fuzzy_expand  (index_core_ranking hot paths)
# ---------------------------------------------------------------------------

def _py_tokens_of(text: str) -> List[str]:
    out: List[str] = []
    for word in _ASCII_WORD.findall(text or ""):
        parts = _py_split_identifier(word)
        out.extend(parts)
        if len(parts) > 1:
            out.append(word.lower())
    return out


def _py_tokenize_rows(rows: Sequence[Sequence[str]], weights: Sequence[float]) -> List[Tuple[Dict[str, float], float]]:
    res: List[Tuple[Dict[str, float], float]] = []
    for fields in rows:
        tf: Dict[str, float] = {}
        length = 0.0
        for field, w in zip(fields, weights):
            toks = _py_tokens_of(field)
            for tok in toks:
                tf[tok] = tf.get(tok, 0) + w
            length += w * len(toks)
        res.append((tf, length))
    return res


def tokenize_rows(rows: Sequence[Sequence[str]], weights: Sequence[float]) -> List[Tuple[Dict[str, float], float]]:
    """Weighted identifier-token frequencies per row: ``[(tf, raw_length), ...]``.

    ``rows[i][k]`` is field ``k`` of row ``i`` weighted by ``weights[k]``; tokens are the
    ASCII-alphanumeric words of the field split into identifier parts (plus the whole
    lowercase word when it has several parts).
    """
    rows = [[str(f) for f in r] for r in rows]
    weights = [float(w) for w in weights]
    size = 2 * sum(len(f) for r in rows for f in r)
    try:
        res = _rust("tokenize_rows", {"rows": rows, "weights": weights}, size)
        _LAST["tokenize_rows"] = "rust"
        return [({k: float(v) for k, v in pairs}, float(length)) for pairs, length in res]
    except _NoRust:
        _LAST["tokenize_rows"] = "python"
        return _py_tokenize_rows(rows, weights)


def _py_edit_distance(a: str, b: str, limit: int) -> int:
    if a == b:
        return 0
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev2: Optional[List[int]] = None
    prev = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if prev2 is not None and i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        if min(cur) > limit:
            return limit + 1
        prev2, prev = prev, cur
    return prev[-1]


def _py_fuzzy_expand(tokens: Sequence[str], vocab: Sequence[str]) -> Dict[str, List[str]]:
    vocab_set = set(vocab)
    out: Dict[str, List[str]] = {}
    for tok in tokens:
        if tok in vocab_set or len(tok) < 4:
            continue
        lim = 0 if len(tok) < 4 else (1 if len(tok) < 8 else 2)
        near = sorted(v for v in vocab_set if _py_edit_distance(tok, v, lim) <= lim)
        if near:
            out[tok] = near[:5]
    return out


def fuzzy_expand(tokens: Sequence[str], vocab: Iterable[str]) -> Dict[str, List[str]]:
    """Map each token missing from ``vocab`` to <=5 sorted near tokens (OSA distance <= 1/2)."""
    tokens = [str(t) for t in tokens]
    vocab = vocab if isinstance(vocab, (list, tuple, set, frozenset)) else list(vocab)
    # Python cost ~ tokens x vocab distance computations; 64 KiB-equivalent gate at ~4k of them.
    size = len(tokens) * len(vocab) * 16
    try:
        res = _rust("fuzzy_expand", {"tokens": tokens, "vocab": list(vocab)}, size)
        _LAST["fuzzy_expand"] = "rust"
        return {k: list(v) for k, v in res}
    except _NoRust:
        _LAST["fuzzy_expand"] = "python"
        return _py_fuzzy_expand(tokens, vocab)

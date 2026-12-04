"""Terser - verify that the host honored an output replacement (backlog 223).

``updatedToolOutput`` is a request, not a guarantee. When a hook replaces output, a small *pending*
record (host, tool_use_id, two short redacted probe strings, claimed saved chars) is stored. Later
(UserPromptSubmit / Stop) a bounded, fail-open read of the transcript tail looks for that tool
result and decides:

* ``honored``    the replacement text reached the transcript
* ``ignored``    the original text did (the host ignored the replacement)
* ``unverified`` no transcript, tool result outside the tail window, or probes inconclusive

``unverified`` is never counted as zero or as ignored. The honored rate is ``honored / (honored +
ignored)`` and is ``None`` when neither was observed. Stored data: categorical counts, short probes
(redacted, dropped if redaction changes them) and no paths.

Not verifiable offline: the transcript schema of each host/version. Only the Claude Code JSONL shape
(``tool_result`` blocks with ``tool_use_id``) is implemented; other hosts record ``unverified``.
"""
from __future__ import annotations

import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from runtime.config import atomic_write_json, state_home

TAIL_BYTES = 256 * 1024
PENDING_TTL_S = 1800.0
MAX_PENDING = 12
IGNORED_WARN_AFTER = 3
_SID_RE = re.compile(r"[^0-9a-zA-Z_.-]")
_STATS_FILE = "hook-verify.json"
_VERSION_ENVS = ("TERSER_HOST_VERSION", "CLAUDE_CODE_VERSION", "CLAUDE_VERSION", "CODEX_VERSION", "ANTIGRAVITY_VERSION")


def _flat(obj: Any) -> str:
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        return "\n".join(v for _, v in sorted(obj.items()) if isinstance(v, str))
    try:
        return json.dumps(obj, default=str)
    except (TypeError, ValueError):
        return ""


def _norm(text: str) -> str:
    return " ".join(str(text or "").split())


def _safe_probe(line: str) -> str:
    probe = _norm(line)[:60]
    if len(probe) < 12:
        return ""
    try:
        from runtime.redaction import contains_private_marker, redact

        if contains_private_marker(probe) or redact(probe) != probe:
            return ""
    except Exception:
        return ""
    return probe


def make_probes(raw: Any, served: Any) -> tuple[str, str]:
    """``(served_marker, raw_probe)``: lines unique to each side; either may be empty."""
    raw_t, served_t = _flat(raw), _flat(served)
    raw_set = {_norm(ln) for ln in raw_t.splitlines()}
    served_set = {_norm(ln) for ln in served_t.splitlines()}
    marker = next((p for ln in served_t.splitlines() if _norm(ln) not in raw_set and (p := _safe_probe(ln))), "")
    raw_probe = next((p for ln in raw_t.splitlines() if _norm(ln) not in served_set and (p := _safe_probe(ln))), "")
    return marker, raw_probe


def host_version(env: dict[str, str] | None = None) -> str:
    env = env if env is not None else os.environ
    for key in _VERSION_ENVS:
        val = (env.get(key) or "").strip()
        if val:
            return re.sub(r"[^0-9A-Za-z_.+-]", "_", val)[:24]
    return "unknown"


def _pending_path(sid: str, env: dict[str, str] | None) -> Path:
    return state_home(env) / "hook-verify" / f"{_SID_RE.sub('_', sid)[:80]}.json"


@contextmanager
def _locked(path: Path, *, wait_s: float = 1.0, stale_s: float = 5.0):
    """Best-effort cross-process lock around a read-modify-write. Fail-open: after ``wait_s`` the
    caller proceeds unlocked (a lost tally is acceptable; a stuck hook is not)."""
    lock = path.with_name(path.name + ".lock")
    held = False
    deadline = time.monotonic() + wait_s
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                os.close(os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                held = True
                break
            except (FileExistsError, PermissionError):  # PermissionError: Windows delete-pending
                try:
                    if time.time() - lock.stat().st_mtime > stale_s:
                        lock.unlink()
                        continue
                except OSError:
                    continue
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.005)
            except OSError:
                break
        yield
    finally:
        if held:
            try:
                lock.unlink()
            except OSError:
                pass


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def record_pending(sid: str, host: str, tool_use_id: str, raw: Any, served: Any, *,
                   env: dict[str, str] | None = None, now: float | None = None) -> bool:
    """Remember a replacement we emitted so it can be verified later. Fail-open."""
    try:
        if not sid:
            return False
        marker, raw_probe = make_probes(raw, served)
        saved = max(0, len(_flat(raw)) - len(_flat(served)))
        entry = {
            "id": str(tool_use_id or "")[:80], "host": host, "ver": host_version(env),
            "ts": time.time() if now is None else now, "marker": marker, "raw": raw_probe, "saved": saved,
        }
        path = _pending_path(sid, env)
        with _locked(path):
            items = _read(path)
            items = items if isinstance(items, list) else []
            items.append(entry)
            atomic_write_json(path, items[-MAX_PENDING:])
        return True
    except Exception:
        return False


def _tool_result_text(transcript: Path, tool_use_id: str) -> str | None:
    """Text of the tool_result block for ``tool_use_id`` in the bounded transcript tail."""
    try:
        size = transcript.stat().st_size
        with transcript.open("rb") as fh:
            if size > TAIL_BYTES:
                fh.seek(size - TAIL_BYTES)
                fh.readline()  # drop the partial first line
            data = fh.read()
    except OSError:
        return None
    found: str | None = None
    for line in data.decode("utf-8", errors="replace").splitlines():
        if tool_use_id not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        stack = [obj]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                if cur.get("type") == "tool_result" and cur.get("tool_use_id") == tool_use_id:
                    found = _flat_content(cur.get("content"))
                stack.extend(v for v in cur.values() if isinstance(v, (dict, list)))
            elif isinstance(cur, list):
                stack.extend(v for v in cur if isinstance(v, (dict, list)))
    return found


def _flat_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(_flat_content(c.get("text") if isinstance(c, dict) and "text" in c else c) for c in content)
    return _flat(content)


def judge(entry: dict[str, Any], text: str | None) -> str:
    if text is None:
        return "unverified"
    hay = _norm(text)
    marker, raw_probe = str(entry.get("marker") or ""), str(entry.get("raw") or "")
    if marker and marker in hay:
        return "honored"
    if raw_probe and raw_probe in hay:
        return "ignored"
    if raw_probe and not marker and hay:
        return "honored"
    return "unverified"


def verify_pending(sid: str, transcript_path: str | None, *, env: dict[str, str] | None = None,
                   now: float | None = None) -> dict[str, int]:
    """Resolve this session's pending replacements against the transcript tail. Fail-open."""
    counts = {"honored": 0, "ignored": 0, "unverified": 0}
    try:
        if not sid:
            return counts
        path = _pending_path(sid, env)
        items = _read(path)
        if not isinstance(items, list) or not items:
            return counts
        now = time.time() if now is None else now
        tp = Path(transcript_path) if transcript_path else None
        usable = bool(tp and tp.is_file())
        keep: list[dict[str, Any]] = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            age = now - float(entry.get("ts") or 0.0)
            text = _tool_result_text(tp, entry["id"]) if usable and entry.get("id") and age >= 0.5 else None  # type: ignore[arg-type]
            verdict = judge(entry, text)
            if verdict == "unverified" and age < PENDING_TTL_S and usable:
                keep.append(entry)  # tool result may not be flushed yet; retry later
                continue
            counts[verdict] += 1
            _tally(entry, verdict, env)
        if keep:
            atomic_write_json(path, keep)
        else:
            path.unlink(missing_ok=True)
    except Exception:
        pass
    return counts


def _tally(entry: dict[str, Any], verdict: str, env: dict[str, str] | None) -> None:
    path = state_home(env) / _STATS_FILE
    with _locked(path):
        _tally_unlocked(path, entry, verdict)


def _tally_unlocked(path: Path, entry: dict[str, Any], verdict: str) -> None:
    data = _read(path)
    data = data if isinstance(data, dict) else {}
    slot = data.setdefault("hosts", {}).setdefault(str(entry.get("host") or "unknown"), {}).setdefault(
        str(entry.get("ver") or "unknown"),
        {"honored": 0, "ignored": 0, "unverified": 0, "consecutive_ignored": 0,
         "saved_chars_honored": 0, "saved_chars_unverified": 0},
    )
    slot[verdict] = int(slot.get(verdict) or 0) + 1
    saved = int(entry.get("saved") or 0)
    if verdict == "honored":
        slot["consecutive_ignored"] = 0
        slot["saved_chars_honored"] = int(slot.get("saved_chars_honored") or 0) + saved
    elif verdict == "ignored":
        slot["consecutive_ignored"] = int(slot.get("consecutive_ignored") or 0) + 1
    else:
        slot["saved_chars_unverified"] = int(slot.get("saved_chars_unverified") or 0) + saved
    data["updated"] = round(time.time(), 1)
    atomic_write_json(path, data)


def honored_summary(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Per host/version honored rate. ``rate`` is None (unknown) when nothing was verified."""
    data = _read(state_home(env) / _STATS_FILE)
    out: dict[str, Any] = {}
    for host, versions in ((data or {}).get("hosts") or {}).items() if isinstance(data, dict) else []:
        for ver, s in (versions or {}).items():
            decided = int(s.get("honored") or 0) + int(s.get("ignored") or 0)
            out[f"{host}/{ver}"] = {
                "honored": int(s.get("honored") or 0), "ignored": int(s.get("ignored") or 0),
                "unverified": int(s.get("unverified") or 0),
                "rate": (int(s.get("honored") or 0) / decided) if decided else None,
                "consecutive_ignored": int(s.get("consecutive_ignored") or 0),
                "saved_chars_honored": int(s.get("saved_chars_honored") or 0),
                "saved_chars_unverified": int(s.get("saved_chars_unverified") or 0),
            }
    return out


def doctor_checks(env: dict[str, str] | None = None) -> list[dict[str, str]]:
    """Doctor-consumable rows: ``{name, status: ok|warn|unverified, detail}``."""
    summary = honored_summary(env)
    if not summary:
        return [{"name": "output_replacement", "status": "unverified",
                 "detail": "no replacement has been verified yet; savings from replaced output are unverified"}]
    rows = []
    for key, s in summary.items():
        if s["consecutive_ignored"] >= IGNORED_WARN_AFTER:
            status, detail = "warn", f"host ignored {s['consecutive_ignored']} replacements in a row; savings are not realized"
        elif s["rate"] is None:
            status, detail = "unverified", f"{s['unverified']} replacement(s) unverified; no honored/ignored evidence"
        else:
            status, detail = "ok", f"honored {s['honored']}/{s['honored'] + s['ignored']} verified ({s['unverified']} unverified)"
        rows.append({"name": f"output_replacement:{key}", "status": status, "detail": detail})
    return rows

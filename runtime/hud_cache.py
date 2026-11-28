"""Resumable HUD aggregates with exact prefix validation."""
from __future__ import annotations

import hashlib
import json
import stat
from collections import Counter
from pathlib import Path

from runtime.config import atomic_write_json, state_home

_VERSION = 1
_MAX_CHECKPOINT = 8 * 1024 * 1024


def _consume(source: Path, kind: str, update):
    key = hashlib.sha256(f"{kind}:{source.resolve()}".encode("utf-8", "surrogatepass")).hexdigest()[:24]
    checkpoint = state_home() / "hud-checkpoints" / f"{key}.json"
    stored = {}
    try:
        if checkpoint.stat().st_size <= _MAX_CHECKPOINT:
            candidate = json.loads(checkpoint.read_bytes())
            if candidate.get("version") == _VERSION:
                stored = candidate
    except (OSError, AttributeError, ValueError):
        pass
    with source.open("rb") as stream:
        offset = stored.get("offset", 0)
        if type(offset) is not int or offset < 0:
            offset, stored = 0, {}
        digest = hashlib.sha256()
        remaining = offset
        while remaining:
            block = stream.read(min(remaining, 1024 * 1024))
            if not block:
                break
            digest.update(block)
            remaining -= len(block)
        state = stored.get("state")
        if remaining or digest.hexdigest() != stored.get("digest") or not isinstance(state, dict):
            stream.seek(0)
            offset, digest, state = 0, hashlib.sha256(), {}
        complete = True

        def records():
            nonlocal complete
            for raw in stream:
                complete = raw.endswith(b"\n")
                digest.update(raw)
                for line in raw.decode("utf-8", "replace").replace("\r\n", "\n").split("\r"):
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(record, dict):
                        yield record

        try:
            result, next_state = update(records(), state)
        except (AttributeError, KeyError, TypeError, ValueError):
            if not offset:
                raise
            stream.seek(0)
            offset, digest, complete = 0, hashlib.sha256(), True
            result, next_state = update(records(), {})
        end = stream.tell()
    if complete and end != offset:
        payload = {"version": _VERSION, "offset": end, "digest": digest.hexdigest(), "state": next_state}
        if len(json.dumps(payload, separators=(",", ":"))) <= _MAX_CHECKPOINT:
            atomic_write_json(checkpoint, payload)
            if not stored:
                _prune_checkpoints(checkpoint)
    return result


def _prune_checkpoints(current: Path) -> None:
    entries = []
    for path in current.parent.glob("*.json"):
        if path == current:
            continue
        try:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                entries.append((info.st_mtime_ns, path))
        except OSError:
            continue
    for _, path in sorted(entries, reverse=True)[63:]:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def transcript(source: Path, host: str, parser):
    from runtime.analytics import SessionStats

    def update(records, state):
        values = state.get("stats")
        if values is not None:
            state["stats"] = SessionStats(path=str(source), **dict(
                values, tool_calls=Counter(values["tool_calls"]), reads=Counter(values["reads"]),
            ))
        stats = parser(source, records=records, resume=state)
        summary = {k: v for k, v in vars(stats).items() if k not in {
            "path", "cwd", "edited", "prompts", "errors", "tool_seq", "decisions",
        }}
        if host == "claude":
            summary.pop("request_usage")
        state["stats"] = summary
        return stats, state

    try:
        return _consume(source, host, update)
    except (OSError, TypeError, KeyError, ValueError, AttributeError):
        return parser(source)


def savings():
    from runtime.autopilot import normalize_savings_row, savings_rows

    def update(records, state):
        groups = state.setdefault("groups", {})
        lifetime = state.setdefault("lifetime", {})
        if not isinstance(groups, dict) or not isinstance(lifetime, dict):
            raise ValueError("Invalid savings checkpoint")
        seen = state.get("seen", 0)
        if type(seen) is not int or seen < 0:
            raise ValueError("Invalid savings checkpoint count")
        for totals in (lifetime, *groups.values()):
            if not isinstance(totals, dict) or any(
                not isinstance(entry, list) or len(entry) != 4 or any(type(value) is not int for value in entry)
                for entry in totals.values()
            ):
                raise ValueError("Invalid savings checkpoint totals")
        for record in records:
            row = normalize_savings_row(record)
            if row is None:
                continue
            cat = str(row.get("cat") or "other")
            sid = row.get("session_id")
            totals = [lifetime]
            if isinstance(sid, str) and sid:
                totals.append(groups.setdefault(sid, {}))
            for group in totals:
                entry = group.setdefault(cat, [0, 0, 0, seen])
                entry[0] += 1
                entry[1] += row["raw_tok"]
                entry[2] += row["saved_tok"]
            seen += 1
        state["seen"] = seen
        return (lifetime, groups), state

    try:
        return _consume(state_home() / "savings.jsonl", "savings", update)
    except (OSError, TypeError, KeyError, ValueError):
        return update(savings_rows(), {})[0]


def savings_totals(lifetime: dict, groups: dict, session: str = "") -> tuple[int, int, dict]:
    if session:
        cats: dict = {}
        for sid, totals in groups.items():
            if sid != session and not sid.startswith(session + "--"):
                continue
            for cat, (count, raw, saved, first) in totals.items():
                entry = cats.setdefault(cat, [0, 0, 0, first])
                entry[0] += count
                entry[1] += raw
                entry[2] += saved
                entry[3] = min(entry[3], first)
    else:
        cats = lifetime
    ordered = sorted(cats.items(), key=lambda pair: pair[1][3])
    return (sum(v[0] for v in cats.values()), sum(v[2] for v in cats.values()),
            {cat: {"events": count, "raw_tok": raw, "saved_tok": saved}
             for cat, (count, raw, saved, _) in ordered})

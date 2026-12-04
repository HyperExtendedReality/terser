"""CLI handlers for jobs, handoff inspection, backup/restore and estimator calibration."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


def _emit(obj: Any, as_json: bool, text: str = "") -> None:
    print(json.dumps(obj, indent=2, default=str) if as_json or not text else text)


def _opt(sub: list[str], name: str, default: str | None = None) -> str | None:
    for i, tok in enumerate(sub):
        if tok == name and i + 1 < len(sub):
            return sub[i + 1]
        if tok.startswith(name + "="):
            return tok.split("=", 1)[1]
    return default


def _spawn_worker(job_id: str, cwd: str) -> int | None:
    cli = Path(__file__).resolve().parent / "cli.py"
    kw: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                          "close_fds": True}
    if os.name == "nt":
        from runtime.config import no_window_kwargs  # hidden console; DETACHED and NEW_GROUP added below
        kw.update(no_window_kwargs())
        kw["creationflags"] |= 0x00000008 | 0x00000200
    else:
        kw["start_new_session"] = True
    try:
        return subprocess.Popen([sys.executable, str(cli), "--cwd", cwd, "jobs", "_run", job_id], **kw).pid
    except OSError:
        return None


def cmd_jobs(cwd: str, sub: list[str]) -> int:
    from runtime import job_manager as jm

    as_json = "--json" in sub
    args = [a for a in sub if a != "--json"]
    action = args[0] if args else "status"
    if action == "start":
        kind = args[1] if len(args) > 1 else ""
        raw = _opt(args, "--params", "") or ""
        try:
            params = json.loads(raw) if raw.strip() else {}
        except ValueError as exc:
            print(f"Invalid --params JSON: {exc}", file=sys.stderr)
            return 2
        deadline = float(_opt(args, "--deadline", str(jm.DEFAULT_DEADLINE_S)) or jm.DEFAULT_DEADLINE_S)
        res = jm.submit(kind, params, workspace=cwd, deadline_s=deadline, start=False)
        if "error" in res:
            _emit(res, True)
            return 1
        if not res.get("duplicate"):
            if "--wait" in args:
                jm.run_queued(res["id"], workspace=cwd)
                res = jm.wait(res["id"], workspace=cwd, timeout=5) or res
            else:
                pid = _spawn_worker(res["id"], cwd)
                if pid is None:
                    jm.cancel(res["id"], workspace=cwd)
                    _emit({"error": "could not start worker process"}, True)
                    return 1
                jm.set_owner(res["id"], pid)
        _emit(res, True)
        return 0
    if action == "_run":
        jm.run_queued(args[1] if len(args) > 1 else "", workspace=cwd)
        return 0
    if action in ("status", "list"):
        if len(args) > 1:
            info = jm.get(args[1], workspace=cwd)
            if info is None:
                _emit({"error": "unknown job"}, True)
                return 1
            _emit(info, True)
            return 0
        rows = jm.list_jobs(workspace=cwd)
        _emit({"kinds": jm.kinds(), "jobs": rows}, as_json,
              "\n".join(f"{r['id']}  {r['kind']:<8} {r['state']:<11} {r.get('progress', 0):.0%}" for r in rows)
              or f"No jobs. Kinds: {', '.join(jm.kinds())}")
        return 0
    if action in ("cancel", "result") and len(args) > 1:
        if action == "cancel":
            res = jm.cancel(args[1], workspace=cwd)
        else:
            res = jm.get(args[1], workspace=cwd, with_result=True) or {"error": "unknown job"}
        _emit(res, True)
        return 1 if "error" in res else 0
    print("Usage: terse jobs start <kind> [--params '{...}'] [--deadline S] [--wait] | status [id] | cancel <id> | result <id>",
          file=sys.stderr)
    return 2


def cmd_handoff(host: str, sub: list[str]) -> int:
    from runtime import handoff_store

    days = float(_opt(sub, "--days", "7") or 7)
    recs = handoff_store.load(since=time.time() - days * 86400, host=None if "--all-hosts" in sub else host)
    summary = handoff_store.summarize(recs)
    if "--json" in sub:
        print(json.dumps({"summary": summary, "records": recs[-int(_opt(sub, "--limit", "20") or 20):]}, indent=2))
        return 0
    u = summary["usage"]
    print(f"{summary['count']} handoff record(s), {summary['incomplete_links']} with unverified parent link (host={host}, {days:g}d)")
    for key, cell in u.items():
        print(f"  {key}: provider={cell['provider']} estimate={cell['estimate']} unknown_records={cell['unknown_count']}")
    for r in recs[-10:]:
        print(f"- {r.get('worker_id', '')[:16]} scope={r.get('scope') or '-'} link={r.get('parent_link')} {'; '.join(r.get('warnings', []))}")
    return 0


def cmd_backup(sub: list[str]) -> int:
    from runtime import sandbox_backup as sb

    if "--list" in sub:
        _emit(sb.list_backups(), True)
        return 0
    res = sb.create(out=_opt(sub, "--out"), native="--no-native" not in sub, keep=int(_opt(sub, "--keep", str(sb.KEEP_DEFAULT)) or sb.KEEP_DEFAULT))
    _emit(res, True)
    return 1 if "error" in res else 0


def cmd_restore(sub: list[str]) -> int:
    from runtime import sandbox_backup as sb

    pos = [a for a in sub if not a.startswith("--")]
    if "--latest" in sub:
        rows = sb.list_backups()
        if not rows:
            _emit({"error": "no backups found"}, True)
            return 1
        pos = [rows[0]["path"]]
    if not pos:
        print("Usage: terse restore <backup-file|--latest> [--force]   (stop Terser processes first)", file=sys.stderr)
        return 2
    res = sb.restore(pos[0], force="--force" in sub)
    _emit(res, True)
    return 1 if "error" in res else 0


def cmd_calibrate(sub: list[str]) -> int:
    from runtime import token_estimator

    paths = [a for a in sub if not a.startswith("--")]
    if not paths:
        print("Usage: terse calibrate <transcript.jsonl|dir> ... [--save]", file=sys.stderr)
        return 2
    files: list[Path] = []
    for p in paths:
        pp = Path(p)
        files += sorted(pp.rglob("*.jsonl")) if pp.is_dir() else [pp]
    report = token_estimator.calibrate_from_logs(files)
    if "--save" in sub and report.get("usable_buckets"):
        report["saved_to"] = str(token_estimator.save_table(report))
    _emit(report, True)
    return 0

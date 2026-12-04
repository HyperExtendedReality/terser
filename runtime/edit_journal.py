"""Durable staging journal for multi-file edits.

Before any target file is touched, the journal records, under its own directory:

* the exact original bytes of every file that exists (``NNN.bak``),
* the exact new bytes (``NNN.new``),
* a ``manifest.json`` with per-file SHA-256 revisions, the owner pid and a state
  (``prepared`` -> ``applying`` -> ``committed`` | ``rolled_back`` | ``rollback_incomplete``).

Guarantees (and limits, stated honestly):

* Every replacement is a same-directory atomic ``os.replace`` and is preceded by a
  per-file revision check against the recorded SHA-256, so concurrent modification
  is refused rather than overwritten.
* A crash or kill between replacements leaves the manifest in ``applying``;
  ``recover()`` decides each file's real state from its hash, rolls back files that
  still equal the journaled new content, and never overwrites a file that matches
  neither revision (a third party's edit).  Those files are reported as unresolved.
* This is not a filesystem transaction: other processes can observe a partly applied
  batch while it is running, and a rollback can be incomplete.  Incomplete rollbacks
  are reported with the exact paths and keep their backups on disk for manual repair.
* The journal stores raw copies of the edited files (not redacted) in the Terser state
  directory until the transaction is committed or rolled back; finished transactions
  are deleted unless ``keep=True``.  Do not treat journal contents as redacted.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

_LIVE_STATES = ("prepared", "applying")
_STALE_SECONDS = 3600.0


class JournalError(Exception):
    """Raised when a transaction cannot be prepared (nothing was written)."""


class ApplyFailed(Exception):
    """Raised by ``Transaction.apply`` after a failed batch; carries the report."""

    def __init__(self, report: "ApplyReport") -> None:
        super().__init__(report.message())
        self.report = report


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fsync_dir(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _atomic_write_bytes(path: Path, data: bytes, *, durable: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.urandom(6).hex()}.terser-tmp")
    try:
        with tmp.open("xb") as fh:
            fh.write(data)
            fh.flush()
            if durable:
                os.fsync(fh.fileno())
        if path.is_file():
            try:
                tmp.chmod(path.stat().st_mode & 0o7777)
            except OSError:
                pass
        os.replace(tmp, path)
        if durable:
            _fsync_dir(path.parent)
    finally:
        tmp.unlink(missing_ok=True)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        try:
            import ctypes

            k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            k32.OpenProcess.restype = ctypes.c_void_p
            handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            code = ctypes.c_ulong()
            ok = k32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))
            k32.CloseHandle(ctypes.c_void_p(handle))
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        except Exception:
            return True  # unknown: assume alive (never recover a possibly-live transaction)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


@dataclass
class ApplyReport:
    txid: str
    ok: bool
    state: str
    applied: list[str] = field(default_factory=list)
    rolled_back: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    reason: str = ""

    @property
    def incomplete_rollback(self) -> bool:
        return bool(self.unresolved)

    def message(self) -> str:
        if self.ok:
            return f"Applied {len(self.applied)} file(s)."
        if self.unresolved:
            return (f"Batch failed: {self.reason}. Rollback incomplete; inspect: {', '.join(self.unresolved)}"
                    f" (journal {self.txid} keeps the original bytes)")
        return f"Batch failed: {self.reason}. All applied file changes were rolled back"

    def as_dict(self) -> dict[str, Any]:
        return {"txid": self.txid, "ok": self.ok, "state": self.state, "applied": self.applied,
                "rolled_back": self.rolled_back, "unresolved": self.unresolved, "reason": self.reason,
                "incomplete_rollback": self.incomplete_rollback}


class Transaction:
    def __init__(self, journal: "EditJournal", directory: Path, manifest: dict[str, Any]) -> None:
        self.journal = journal
        self.dir = directory
        self.manifest = manifest

    @property
    def txid(self) -> str:
        return str(self.manifest["txid"])

    def _save(self) -> None:
        _atomic_write_bytes(self.dir / "manifest.json",
                            json.dumps(self.manifest, indent=1).encode("utf-8"), durable=self.journal.durable)

    def _entry_state(self, entry: dict[str, Any]) -> str:
        """'before' | 'after' | 'missing' | 'other' from the real file content."""
        return _classify(entry)

    def apply(
        self,
        write_fn: Callable[[Path, str], None] | None = None,
        *,
        cancelled: Callable[[], bool] | None = None,
        keep: bool = False,
    ) -> ApplyReport:
        """Apply every entry in order; roll back everything on the first failure."""
        entries = self.manifest["entries"]
        self.manifest["state"] = "applying"
        self._save()
        write = write_fn or (lambda p, text: _atomic_write_bytes(p, text.encode("utf-8"), durable=self.journal.durable))
        applied: list[dict[str, Any]] = []
        try:
            for entry in entries:
                if cancelled is not None and cancelled():
                    raise _Abort("cancelled before all files were written")
                state = _classify(entry)
                expected = "missing" if entry["created"] else "before"
                if state != expected:
                    raise _Abort(f"{entry['rel']} changed during application")
                entry["status"] = "applying"
                self._save()
                after_text = (self.dir / entry["staged"]).read_bytes().decode("utf-8")
                write(Path(entry["path"]), after_text)
                entry["status"] = "applied"
                applied.append(entry)
                self._save()
        except (Exception, KeyboardInterrupt) as exc:
            reason = str(exc) or type(exc).__name__
            in_flight = [e for e in entries if e["status"] == "applying"]
            return self._rollback(applied + in_flight, reason, write_fn)
        self.manifest["state"] = "committed"
        self._save()
        report = ApplyReport(self.txid, True, "committed", applied=[e["path"] for e in applied])
        if not keep:
            shutil.rmtree(self.dir, ignore_errors=True)
        return report

    def _rollback(self, targets: list[dict[str, Any]], reason: str,
                  write_fn: Callable[[Path, str], None] | None) -> ApplyReport:
        rolled: list[str] = []
        unresolved: list[str] = []
        for entry in reversed(targets):
            ok = _restore_entry(self.dir, entry, write_fn)
            if ok is True:
                rolled.append(entry["rel"])
            elif ok is False:
                unresolved.append(entry["rel"])
        state = "rollback_incomplete" if unresolved else "rolled_back"
        self.manifest["state"] = state
        self._save()
        if not unresolved:
            shutil.rmtree(self.dir, ignore_errors=True)
        report = ApplyReport(self.txid, False, state, rolled_back=rolled, unresolved=unresolved, reason=reason)
        raise ApplyFailed(report)


class _Abort(Exception):
    pass


def _file_sha(path: Path) -> str | None:
    try:
        if path.is_file():
            return sha256_bytes(path.read_bytes())
    except OSError:
        return "unreadable"
    return None


def _classify(entry: dict[str, Any]) -> str:
    cur = _file_sha(Path(entry["path"]))
    if cur is None:
        return "missing" if entry["created"] or entry["before_sha"] is None else "other"
    if cur == entry["after_sha"] and cur != entry["before_sha"]:
        return "after"
    if cur == entry["before_sha"]:
        return "before"
    return "other"


def _restore_entry(directory: Path, entry: dict[str, Any],
                   write_fn: Callable[[Path, str], None] | None = None) -> bool | None:
    """Undo one entry. True = restored, False = could not (conflict/error), None = nothing to undo."""
    path = Path(entry["path"])
    state = _classify(entry)
    try:
        if state == "after":
            if entry["created"]:
                path.unlink()
            else:
                backup = (directory / entry["backup"]).read_bytes()
                if write_fn is not None:
                    write_fn(path, backup.decode("utf-8"))
                else:
                    _atomic_write_bytes(path, backup)
            return True
        if state in ("before", "missing"):
            return None
        return False  # "other": third-party content; never overwrite it
    except (OSError, UnicodeDecodeError):
        return False


class EditJournal:
    def __init__(self, base: Path | str, *, durable: bool = True) -> None:
        self.base = Path(base)
        self.durable = durable

    def prepare(
        self,
        files: Iterable[tuple[Path, str | None, str, str | None]],
        *,
        root: Path | str = "",
    ) -> Transaction:
        """Stage ``(path, original_text_or_None, new_text, expected_revision)`` tuples.

        ``original_text`` is ``None`` for a file that must not exist yet.  A mismatching
        ``expected_revision`` (SHA-256) or a file that no longer equals ``original_text``
        raises ``JournalError`` before anything is written.
        """
        items = list(files)
        txid = f"{int(time.time())}-{uuid.uuid4().hex[:10]}"
        directory = self.base / txid
        try:
            directory.mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            raise JournalError(f"cannot create edit journal at {directory}: {exc}") from exc
        entries: list[dict[str, Any]] = []
        try:
            for i, (path, before, after, expected) in enumerate(items):
                path = Path(path)
                cur = _file_sha(path)
                if before is None:
                    if path.exists():
                        raise JournalError(f"{path} appeared since staging")
                    before_sha = None
                else:
                    before_bytes = before.encode("utf-8")
                    before_sha = sha256_bytes(before_bytes)
                    if cur != before_sha:
                        raise JournalError(f"{path} changed during staging")
                if expected is not None and cur != expected:
                    raise JournalError(f"{path} changed since the requested revision")
                after_bytes = after.encode("utf-8")
                entry = {
                    "path": str(path), "rel": _rel(path, root), "created": before is None,
                    "before_sha": before_sha, "after_sha": sha256_bytes(after_bytes),
                    "backup": f"{i:03d}.bak", "staged": f"{i:03d}.new", "status": "pending",
                }
                if before is not None:
                    _atomic_write_bytes(directory / entry["backup"], before.encode("utf-8"), durable=self.durable)
                _atomic_write_bytes(directory / entry["staged"], after_bytes, durable=self.durable)
                entries.append(entry)
            manifest = {"version": 1, "txid": txid, "pid": os.getpid(), "created": time.time(),
                        "root": str(root), "state": "prepared", "entries": entries}
            tx = Transaction(self, directory, manifest)
            tx._save()
            return tx
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise


def _rel(path: Path, root: Path | str) -> str:
    try:
        return path.relative_to(Path(root)).as_posix() if root else path.as_posix()
    except ValueError:
        return path.as_posix()


def recover(base: Path | str, *, include_live: bool = False, now: float | None = None) -> list[dict[str, Any]]:
    """Resolve interrupted transactions left by dead processes.

    Files that still equal the journaled new content are rolled back from the journaled
    original bytes.  Files matching neither revision are left untouched and reported in
    ``unresolved``.  Live owners (pid alive and manifest recently written) are skipped
    unless ``include_live``.
    """
    base = Path(base)
    reports: list[dict[str, Any]] = []
    if not base.is_dir():
        return reports
    clock = time.time() if now is None else now
    for directory in sorted(p for p in base.iterdir() if p.is_dir()):
        mpath = directory / "manifest.json"
        try:
            manifest = json.loads(mpath.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            if clock - _mtime(directory) > _STALE_SECONDS:
                reports.append({"txid": directory.name, "state": "corrupt", "unresolved": [directory.name],
                                "note": "manifest unreadable; journal kept for manual inspection"})
            continue
        state = manifest.get("state")
        if state not in _LIVE_STATES:
            continue
        stale = clock - _mtime(mpath) > _STALE_SECONDS
        if not include_live and _pid_alive(int(manifest.get("pid") or 0)) and not stale:
            reports.append({"txid": manifest["txid"], "state": state, "skipped": "owner process is still running"})
            continue
        rolled: list[str] = []
        unresolved: list[str] = []
        for entry in reversed(manifest["entries"]):
            result = _restore_entry(directory, entry)
            if result is True:
                rolled.append(entry["rel"])
            elif result is False:
                unresolved.append(entry["rel"])
            _cleanup_tmp(Path(entry["path"]))
        final = "rollback_incomplete" if unresolved else "rolled_back"
        manifest["state"] = final
        try:
            _atomic_write_bytes(mpath, json.dumps(manifest, indent=1).encode("utf-8"))
        except OSError:
            pass
        if not unresolved:
            shutil.rmtree(directory, ignore_errors=True)
        reports.append({"txid": manifest["txid"], "state": final, "rolled_back": rolled, "unresolved": unresolved,
                        "incomplete_rollback": bool(unresolved)})
    return reports


def prune(base: Path | str, *, max_age_seconds: float = 7 * 86400.0, now: float | None = None) -> int:
    """Delete finished (committed / rolled_back) journals older than the retention window."""
    base = Path(base)
    if not base.is_dir():
        return 0
    clock = time.time() if now is None else now
    removed = 0
    for directory in base.iterdir():
        try:
            manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if manifest.get("state") in ("committed", "rolled_back") and clock - _mtime(directory) > max_age_seconds:
            shutil.rmtree(directory, ignore_errors=True)
            removed += 1
    return removed


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


_TMP_RE = re.compile(r"^\..+\.[0-9a-f]{12,16}\.terser-tmp$")


def _cleanup_tmp(target: Path) -> None:
    try:
        for p in target.parent.iterdir():
            if p.name.startswith(f".{target.name}.") and _TMP_RE.match(p.name):
                p.unlink(missing_ok=True)
    except OSError:
        pass

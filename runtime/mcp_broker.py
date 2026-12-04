"""Programmatic MCP broker: compose many tool calls locally, emit only the answer.

A trusted program (a Python callable receiving a :class:`BrokerContext`) can call
several configured MCP tools, branch, paginate, filter, join and aggregate the
results in-process, and return/``emit`` only what was asked for, so intermediate
results never enter model context.  The broker is transport-agnostic: it talks to an
injected ``call_tool(server, tool, args) -> result`` so it is testable with fakes and
reusable over the real stdio proxy.

What the broker enforces
    * per-operation authorization on EVERY call (``runtime.mcp_policy.authorize`` when
      present, else deny-by-default unless the tool is annotated read-only);
    * call-count, concurrency, per-call timeout, overall deadline and output budgets;
    * structured, stable error codes; cooperative cancellation (``cancel()``);
    * an audit log / provenance record per call that stores an argument DIGEST, never
      argument values or results (so secrets passed as arguments are not logged).

What it does NOT do (stated, not hidden)
    * It is not atomic: side-effecting calls that already completed are never undone.
      The result reports ``atomic: False`` and how many possibly side-effecting calls ran.
    * A transport call blocked in a thread cannot be forcibly interrupted; on timeout or
      cancellation its late result is discarded and it is counted in ``abandoned_calls``.
    * The deadline and cancellation are checked at call boundaries; an in-process trusted
      program that loops without calling the broker is not preempted.  The separate
      ``code_sandbox.run_brokered`` path requires filesystem and network confinement
      by default and fails closed when unavailable. Resource limits alone do not make
      untrusted programs safe.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from runtime import value_handles

CallTool = Callable[[str, str, dict], Any]
_MAX_ROWS = 100_000


class BrokerError(Exception):
    """Structured broker failure. ``code`` is stable: denied, call_limit, timeout, cancelled,
    deadline, transport_error, tool_error, result_too_large, bad_request, handle_error,
    program_error."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details

    def as_dict(self) -> dict[str, Any]:
        out = {"code": self.code, "message": self.message}
        out.update(self.details)
        return out


@dataclass
class BrokerLimits:
    max_calls: int = 50
    max_concurrency: int = 4
    call_timeout: float = 30.0
    deadline: float = 120.0
    max_output_chars: int = 20_000
    max_result_chars: int = 2_000_000
    max_pages: int = 20
    max_audit_records: int = 500


def _canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canon(value).encode("utf-8", errors="replace")).hexdigest()


def _decision(obj: Any) -> tuple[bool, str]:
    """Interpret a policy Decision duck-typed (bool, dict, or object with allow-ish fields)."""
    if isinstance(obj, bool):
        return obj, "" if obj else "denied by policy"
    if isinstance(obj, tuple) and len(obj) == 2 and isinstance(obj[0], bool):
        return obj[0], str(obj[1])
    getter = obj.get if isinstance(obj, dict) else (lambda k, d=None: getattr(obj, k, d))
    reason = str(getter("reason", "") or "")
    for key in ("allowed", "allow", "permitted"):
        val = getter(key, None)
        if isinstance(val, bool):
            return val, reason
    for key in ("action", "decision", "verdict", "outcome"):
        val = getter(key, None)
        if val is not None:
            text = str(getattr(val, "value", val)).lower()
            return text in ("allow", "allowed", "permit", "permitted"), reason or text
    return False, reason or "unrecognized policy decision (denied)"


def _fallback(obj: Any) -> str | None:
    """Eager-fallback hint from a policy decision (``fallback`` field), else None."""
    getter = obj.get if isinstance(obj, dict) else (lambda k, d=None: getattr(obj, k, d))
    try:
        val = getter("fallback", None)
    except Exception:
        return None
    return val if isinstance(val, str) and val else None


def default_authorize(server: str, tool: str, args: dict, annotations: dict | None) -> tuple[bool, str]:
    """Fail closed when the policy module is unavailable; hints are not authorization."""
    return False, "authorization policy unavailable; expose tools individually"


def _policy_authorize() -> Callable[..., Any] | None:
    try:
        from runtime import mcp_policy  # type: ignore[attr-defined]

        return getattr(mcp_policy, "authorize", None)
    except Exception:
        return None


def normalize_result(result: Any) -> tuple[Any, list[str], bool]:
    """MCP result -> (plain value, warnings, plain_json?).

    ``structuredContent`` or a single JSON text block becomes plain JSON.  Results with
    non-text (multimodal) content are returned unchanged with plain_json False so callers
    never transform away content they cannot represent.
    """
    warnings: list[str] = []
    if not isinstance(result, dict):
        return result, warnings, True
    raw_warn = result.get("warnings")
    if isinstance(raw_warn, list):
        warnings.extend(str(w) for w in raw_warn)
    if result.get("isError") is True:
        text = " ".join(str(c.get("text", "")) for c in result.get("content", []) if isinstance(c, dict))
        raise BrokerError("tool_error", (text or "tool reported an error")[:500])
    if isinstance(result.get("structuredContent"), (dict, list)):
        return result["structuredContent"], warnings, True
    content = result.get("content")
    if isinstance(content, list):
        if any(not (isinstance(c, dict) and c.get("type") == "text") for c in content):
            return result, warnings, False
        if len(content) == 1:
            try:
                return json.loads(content[0].get("text", "")), warnings, True
            except ValueError:
                return content[0].get("text", ""), warnings, True
        return [c.get("text", "") for c in content], warnings, True
    return result, warnings, True


# --- pure local data helpers (usable from programs) -----------------------------------

def join_rows(left: list[dict], right: list[dict], key: str, right_key: str | None = None,
              how: str = "inner") -> list[dict]:
    if len(left) > _MAX_ROWS or len(right) > _MAX_ROWS:
        raise BrokerError("bad_request", f"join inputs are limited to {_MAX_ROWS} rows")
    rkey = right_key or key
    index: dict[Any, list[dict]] = {}
    for row in right:
        index.setdefault(_hashable(row.get(rkey)), []).append(row)
    out: list[dict] = []
    for row in left:
        matches = index.get(_hashable(row.get(key)), [])
        if matches:
            out.extend({**m, **row} for m in matches)
        elif how == "left":
            out.append(dict(row))
    return out


def aggregate(rows: list[dict], group_by: str | None = None, **ops: tuple) -> list[dict]:
    """Group and aggregate. ``ops``: name=("count",) | ("sum"|"min"|"max"|"avg", field)."""
    if len(rows) > _MAX_ROWS:
        raise BrokerError("bad_request", f"aggregate input is limited to {_MAX_ROWS} rows")
    groups: dict[Any, list[dict]] = {}
    for row in rows:
        groups.setdefault(_hashable(row.get(group_by)) if group_by else None, []).append(row)
    result = []
    for gkey, members in groups.items():
        out: dict[str, Any] = {group_by: members[0].get(group_by)} if group_by else {}
        for name, op in ops.items():
            kind = op[0]
            if kind == "count":
                out[name] = len(members)
                continue
            vals = [m[op[1]] for m in members if isinstance(m.get(op[1]), (int, float)) and not isinstance(m.get(op[1]), bool)]
            if not vals:
                out[name] = None
            elif kind == "sum":
                out[name] = sum(vals)
            elif kind == "min":
                out[name] = min(vals)
            elif kind == "max":
                out[name] = max(vals)
            elif kind == "avg":
                out[name] = sum(vals) / len(vals)
            else:
                raise BrokerError("bad_request", f"unknown aggregate op {kind!r}")
        result.append(out)
    return result


def _hashable(value: Any) -> Any:
    try:
        hash(value)
        return value
    except TypeError:
        return _canon(value)


class BrokerContext:
    """The only object a brokered program touches."""

    def __init__(self, broker: "Broker") -> None:
        self._b = broker
        self.join = join_rows
        self.aggregate = aggregate

    # -- calls -----------------------------------------------------------------------
    def call(self, server: str, tool: str, args: dict | None = None, *, transform: dict | None = None,
             cache: bool = False, timeout: float | None = None) -> Any:
        return self._b._call(server, tool, args or {}, transform=transform, cache=cache, timeout=timeout)

    def try_call(self, server: str, tool: str, args: dict | None = None, **kw: Any) -> dict[str, Any]:
        try:
            return {"ok": True, "value": self.call(server, tool, args, **kw)}
        except BrokerError as exc:
            self._b._errors.append({"server": server, "tool": tool, **exc.as_dict()})
            return {"ok": False, "error": exc.as_dict()}

    def call_many(self, requests: Iterable[tuple], *, max_concurrency: int | None = None) -> list[dict[str, Any]]:
        """Run ``(server, tool, args)`` requests with bounded concurrency; ordered results."""
        reqs = list(requests)
        if not reqs:
            return []
        workers = max(1, min(max_concurrency or self._b.limits.max_concurrency, self._b.limits.max_concurrency, len(reqs)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self.try_call, r[0], r[1], r[2] if len(r) > 2 else None) for r in reqs]
            return [f.result() for f in futures]

    def paginate(self, server: str, tool: str, args: dict | None = None, *, cursor_arg: str = "cursor",
                 next_cursor: Callable[[Any], Any] | None = None, items: Callable[[Any], list] | None = None,
                 max_pages: int | None = None) -> list[Any]:
        limit = min(max_pages or self._b.limits.max_pages, self._b.limits.max_pages)
        nxt = next_cursor or _default_next_cursor
        pick = items or _default_items
        base = dict(args or {})
        out: list[Any] = []
        seen: set[str] = set()
        for page in range(limit):
            value = self.call(server, tool, base)
            out.extend(pick(value))
            cursor = nxt(value)
            if cursor in (None, "", False):
                return out
            token = _canon(cursor)
            if token in seen:
                self._b.warnings.append("pagination stopped: cursor repeated")
                return out
            seen.add(token)
            base[cursor_arg] = cursor
        self._b.warnings.append(f"pagination stopped at max_pages={limit}; more data may exist")
        return out

    # -- local processing --------------------------------------------------------------
    def transform(self, value: Any, spec: dict) -> Any:
        return self._b._transform(value, spec)

    def handle(self, value: Any, destination: tuple[str, str], *, ttl: float = 300.0, max_uses: int = 1) -> str:
        return self._b.handles.issue(value, session=self._b.session, source_tool="broker",
                                     destination=destination, ttl=ttl, max_uses=max_uses)

    def emit(self, value: Any, *, sources: list[int] | None = None) -> bool:
        return self._b._emit(value, sources)

    def warn(self, text: str) -> None:
        self._b.warnings.append(str(text)[:300])

    @property
    def cancelled(self) -> bool:
        return self._b._cancel.is_set()


def _default_next_cursor(value: Any) -> Any:
    if isinstance(value, dict):
        for key in ("nextCursor", "next_cursor", "next", "cursor"):
            if value.get(key):
                return value[key]
    return None


def _default_items(value: Any) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for key in ("items", "results", "data", "rows", "entries"):
            if isinstance(value.get(key), list):
                return value[key]
    return [value]


class Broker:
    def __init__(
        self,
        call_tool: CallTool,
        *,
        authorize: Callable[..., Any] | None = None,
        annotations: Callable[[str, str], dict | None] | dict[str, dict] | None = None,
        limits: BrokerLimits | None = None,
        session: str = "broker",
        handles: value_handles.HandleStore | None = None,
        audit_path: str | None = None,
        archive: Callable[[Any], str | None] | None = None,
        checkpoint: Any = None,
        clock: Callable[[], float] = time.monotonic,
        authority_workspace: str | None = None,
        authority_env: dict[str, str] | None = None,
    ) -> None:
        self._authority_workspace = authority_workspace
        self._authority_env = authority_env
        self._transport = call_tool
        self._authorize = authorize
        self._annotations = annotations
        self.limits = limits or BrokerLimits()
        self.session = session
        self.handles = handles or value_handles.HandleStore()
        self._audit_path = audit_path
        self._archive = archive
        self._checkpoint = checkpoint
        self._clock = clock
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(max(1, self.limits.max_concurrency))
        self._cancel = threading.Event()
        self._reset()

    def _reset(self) -> None:
        self.audit: list[dict[str, Any]] = []
        self.warnings: list[str] = []
        self._errors: list[dict[str, Any]] = []
        self._outputs: list[Any] = []
        self._provenance: list[dict[str, Any]] = []
        self._out_chars = 0
        self._dropped = 0
        self._calls = 0
        self._seq = 0
        self._side_effect_calls = 0
        self._abandoned = 0
        self._started = self._clock()
        self._audit_dropped = 0

    def cancel(self) -> None:
        """Request cooperative cancellation; pending waits return ``cancelled``."""
        self._cancel.set()

    # -- running ---------------------------------------------------------------------
    def run(self, program: Callable[[BrokerContext], Any]) -> dict[str, Any]:
        self._reset()
        self._cancel.clear()
        ctx = BrokerContext(self)
        error: dict[str, Any] | None = None
        try:
            ret = program(ctx)
            if ret is not None:
                self._emit(ret, None)
        except BrokerError as exc:
            error = exc.as_dict()
        except Exception as exc:  # program bug: structured, not a crash
            error = BrokerError("program_error", f"{type(exc).__name__}: {str(exc)[:300]}").as_dict()
        finally:
            self.handles.revoke_session(self.session)
        return {
            "ok": error is None,
            "error": error,
            "output": list(self._outputs),
            "output_chars": self._out_chars,
            "truncated": self._dropped > 0,
            "dropped_outputs": self._dropped,
            "errors": list(self._errors),
            "warnings": list(self.warnings),
            "calls": self._calls,
            "cancelled": self._cancel.is_set(),
            "atomic": False,
            "side_effect_calls": self._side_effect_calls,
            "abandoned_calls": self._abandoned,
            "provenance": list(self._provenance),
            "audit": [dict(r) for r in self.audit],
            "audit_dropped": self._audit_dropped,
            "elapsed_ms": int((self._clock() - self._started) * 1000),
        }

    # -- internals -------------------------------------------------------------------
    def _annotations_for(self, server: str, tool: str) -> dict | None:
        src = self._annotations
        if callable(src):
            return src(server, tool)
        if isinstance(src, dict):
            return src.get(f"{server}/{tool}") or src.get(tool)
        return None

    def _authorized(self, server: str, tool: str, args: dict, ann: dict | None) -> tuple[bool, str, str | None]:
        """Returns (allowed, reason, fallback). ``fallback`` is "expose_individually" when the
        host's own per-tool approval should handle the tool (eager mode) instead of the broker."""
        auth = self._authorize or _policy_authorize()
        if auth is None:
            ok, why = default_authorize(server, tool, args, ann)
            return ok, why, "expose_individually"
        try:
            raw = auth(server, tool, args, ann)
            ok, why = _decision(raw)
            return ok, why, (None if ok else _fallback(raw))
        except Exception as exc:
            return False, f"authorization error (denied): {type(exc).__name__}", None

    def _authority_refusal(self, server: str, tool: str) -> str | None:
        """Opt-in memory-authority gate (TERSER_MEMORY_AUTHORITY_GATE); refusal only, never permission."""
        import os
        from runtime import authority_gate
        env = {**os.environ, **(self._authority_env or {})}
        if authority_gate.mode(env) == "off":
            return None
        verdict = authority_gate.evaluate(
            self._authority_workspace or os.getcwd(),
            [(f"{server}/{tool}".casefold(), "call_tool"), (tool.casefold(), "call_tool")], env=env)
        return None if verdict["allowed"] else verdict["reason"]

    def _record(self, rec: dict[str, Any]) -> None:
        with self._lock:
            if len(self.audit) < self.limits.max_audit_records:
                self.audit.append(rec)
            else:
                self._audit_dropped += 1
        if self._audit_path:
            try:
                with open(self._audit_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, separators=(",", ":"), default=str) + "\n")
            except OSError:
                if "audit log write failed" not in self.warnings:
                    self.warnings.append("audit log write failed")

    def _remaining(self) -> float:
        return self.limits.deadline - (self._clock() - self._started)

    def _call(self, server: str, tool: str, args: dict, *, transform: dict | None, cache: bool,
              timeout: float | None) -> Any:
        if not isinstance(server, str) or not isinstance(tool, str) or not server or not tool or not isinstance(args, dict):
            raise BrokerError("bad_request", "call needs string server/tool and an object of arguments")
        with self._lock:
            self._seq += 1
            seq = self._seq
        rec: dict[str, Any] = {"seq": seq, "ts": time.time(), "server": server, "tool": tool,
                               "args_sha256": _digest(args)}
        started = self._clock()

        def fail(code: str, message: str, status: str | None = None, **details: Any) -> BrokerError:
            rec.update({"status": status or code, "error_code": code,
                        "duration_ms": int((self._clock() - started) * 1000)})
            self._record(rec)
            return BrokerError(code, message, seq=seq, **details)

        if self._cancel.is_set():
            raise fail("cancelled", "broker run was cancelled")
        if self._remaining() <= 0:
            raise fail("deadline", "broker deadline exceeded")
        ann = self._annotations_for(server, tool)
        ok, reason, fallback = self._authorized(server, tool, args, ann)
        rec.update({"decision": "allow" if ok else "deny", "reason": reason[:200]})
        if not ok:
            extra = {"fallback": fallback} if fallback else {}
            raise fail("denied", f"{server}/{tool} not authorized: {reason}", status="denied", **extra)
        refusal = self._authority_refusal(server, tool)
        if refusal:
            rec.update({"decision": "deny", "reason": refusal[:200]})
            raise fail("denied", f"{server}/{tool} refused: {refusal}", status="denied")
        readonly = bool(ann and ann.get("readOnlyHint") is True and ann.get("destructiveHint") is not True)
        key = _digest([server, tool, args]) if (cache and readonly and self._checkpoint is not None) else None
        if key is not None:
            hit = self._checkpoint.get(key)
            if hit is not None:
                rec.update({"status": "ok", "cached": True, "duration_ms": 0})
                self._record(rec)
                return self._finalize(hit["value"], transform, rec)
        with self._lock:
            if self._calls >= self.limits.max_calls:
                over = True
            else:
                over = False
                self._calls += 1
                if not readonly:
                    self._side_effect_calls += 1
        if over:
            raise fail("call_limit", f"call limit {self.limits.max_calls} reached")
        try:
            real_args = value_handles.substitute(args, self.handles, session=self.session, destination=(server, tool))
        except value_handles.HandleError as exc:
            raise fail("handle_error", f"handle rejected: {exc.code}", status="handle_error", handle_code=exc.code)
        wait = min(timeout or self.limits.call_timeout, self.limits.call_timeout, max(0.001, self._remaining()))
        try:
            raw = self._invoke(server, tool, real_args, wait)
        except BrokerError as exc:
            raise fail(exc.code, exc.message, **exc.details)
        try:
            value, warns, plain = normalize_result(raw)
        except BrokerError as exc:
            raise fail(exc.code, exc.message)
        self.warnings.extend(w for w in warns if w not in self.warnings)
        size = len(_canon(value))
        rec.update({"status": "ok", "result_chars": size, "duration_ms": int((self._clock() - started) * 1000)})
        if size > self.limits.max_result_chars:
            raise fail("result_too_large", f"result is {size} chars (limit {self.limits.max_result_chars})")
        if key is not None and plain:
            try:
                self._checkpoint.set(key, {"value": value}) if hasattr(self._checkpoint, "set") \
                    else self._checkpoint.__setitem__(key, {"value": value})
            except Exception:
                pass
        self._record(rec)
        return self._finalize(value, transform, rec, plain=plain)

    def _invoke(self, server: str, tool: str, args: dict, wait: float) -> Any:
        box: dict[str, Any] = {}
        done = threading.Event()

        def work() -> None:
            try:
                box["value"] = self._transport(server, tool, args)
            except BaseException as exc:  # transport faults become structured errors
                box["error"] = exc
            finally:
                done.set()

        with self._slots:
            if self._cancel.is_set():
                raise BrokerError("cancelled", "broker run was cancelled")
            thread = threading.Thread(target=work, daemon=True, name="terser-broker-call")
            thread.start()
            end = self._clock() + wait
            while not done.wait(0.01):
                if self._cancel.is_set():
                    self._abandoned += 1
                    raise BrokerError("cancelled", "broker run was cancelled; late result discarded")
                if self._clock() >= end:
                    self._abandoned += 1
                    raise BrokerError("timeout", f"call exceeded {wait:g}s; late result discarded")
        if "error" in box:
            exc = box["error"]
            raise BrokerError("transport_error", f"transport raised {type(exc).__name__} (message withheld: may contain secrets)")
        return box["value"]

    def _finalize(self, value: Any, transform: dict | None, rec: dict[str, Any], *, plain: bool = True) -> Any:
        if transform is None:
            return value
        if not plain:
            self.warnings.append(f"{rec['server']}/{rec['tool']}: non-JSON or multimodal result returned unchanged")
            return value
        return self._transform(value, transform, rec)

    def _transform(self, value: Any, spec: dict, rec: dict[str, Any] | None = None) -> Any:
        try:
            from runtime import mcp_transforms
        except Exception:
            self.warnings.append("mcp_transforms unavailable; original value returned")
            return value
        try:
            out = mcp_transforms.apply(value, spec)
        except ValueError as exc:
            self.warnings.append(f"transform rejected ({str(exc)[:120]}); original value returned")
            return value
        if self._archive is not None and len(_canon(out)) < len(_canon(value)):
            try:
                aid = self._archive(value)
            except Exception:
                aid = None
            if aid:
                self.warnings.append(f"original result archived as {aid}")
                if rec is not None:
                    rec["archive_id"] = aid
        return out

    def _emit(self, value: Any, sources: list[int] | None) -> bool:
        size = len(_canon(value))
        with self._lock:
            if self._out_chars + size > self.limits.max_output_chars:
                self._dropped += 1
                return False
            self._out_chars += size
            self._outputs.append(value)
            seqs = sources if sources is not None else [r["seq"] for r in self.audit if r.get("status") == "ok"]
            self._provenance.append({"output_index": len(self._outputs) - 1, "calls": seqs[:64],
                                     "calls_total": len(seqs)})
        return True

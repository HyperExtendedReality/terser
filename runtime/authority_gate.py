"""Opt-in advisory gate that consults memory_authority.check before Terser-owned operations.

Only Terser's own batch/broker/workflow steps use this. It can only *refuse*: an allowed
result means "no trusted record forbids this", never permission, and callers must still run
their normal permission policy first. Disabled by default (TERSER_MEMORY_AUTHORITY_GATE=1 to
enable). Absent records, unknown or advisory-permit decisions leave behavior unchanged;
`deny` and `conflict` refuse with an explanation. If the gate is enabled and the store
itself cannot be consulted for a reason other than "no records", the operation is refused
(fail closed) only when TERSER_MEMORY_AUTHORITY_GATE=strict."""
from __future__ import annotations

import os
from typing import Any, Mapping

ENV_FLAG = "TERSER_MEMORY_AUTHORITY_GATE"
_ON = {"1", "true", "yes", "on", "advisory", "strict"}


def mode(env: Mapping[str, str] | None = None) -> str:
    """Return "off", "on" or "strict"."""
    raw = str((env if env is not None else os.environ).get(ENV_FLAG, "")).strip().casefold()
    if raw == "strict":
        return "strict"
    return "on" if raw in _ON else "off"


def evaluate(workspace: str, targets: list[tuple[str, str]], *, actor: str = "terser",
             env: Mapping[str, str] | None = None, store: Any = None) -> dict[str, Any]:
    """targets: [(resource, action), ...]; the worst decision wins (deny/conflict refuse)."""
    level = mode(env)
    out: dict[str, Any] = {"allowed": True, "gate": level, "decision": "unknown", "reason": "",
                           "advisory": True}
    if level == "off":
        out["decision"] = "disabled"
        return out
    try:
        if store is None:
            from runtime.memory import MemoryStore
            store = MemoryStore(workspace, dict(env) if env is not None else None)
        worst = None
        for resource, action in targets:
            res = store.authority("check", actor=actor, resource=resource, action=action)
            if res["decision"] in ("deny", "conflict"):
                worst = res
                break
            if any(str(m).startswith("check failed closed") for m in res.get("missing", [])) and level == "strict":
                worst = {**res, "decision": "error"}
                break
        if worst is not None:
            ids = [g["id"] for g in worst.get("governing", [])]
            out.update(allowed=False, decision=worst["decision"], records=ids,
                       reason=f"memory authority {worst['decision']} (records {', '.join(ids) or 'n/a'}); "
                              "advisory gate refused this Terser-run step")
    except Exception as error:
        if level == "strict":
            out.update(allowed=False, decision="error",
                       reason=f"memory authority unavailable ({type(error).__name__}); strict gate refused")
    return out

"""Registry of extra index actions (generic, guarded) for `index_mcp`.

Sources, merged in order (first definition of a name wins; built-in actions are never shadowed):
  1. this agent's modules: index_openapi, index_core_freshness, index_core_graphcache
  2. `runtime.index_extra_actions.ACTIONS` (optional; see docs/index-core.md for the contract)

Entry contract for `index_extra_actions.ACTIONS[name]`:
  {"handler": callable(args: dict, ctx) -> dict, "doc": str, "readonly": bool, "args": str (optional hint)}
`ctx` is the repo graph context (`index_mcp._GraphCtx`) for `args["repo"]` / the cwd repo, or `None`
when no repository resolves.  A handler that needs a repository must check for `None` itself.
Internal modules use `{"handler": callable(ctx, args), "desc": str, "args": str}` and are only called
with a resolved context.  Handler exceptions are converted to `{"error": ...}`; a broken or missing
extra module never prevents the index server from starting.
"""
from __future__ import annotations

from typing import Any

_INTERNAL = ("index_openapi", "index_core_freshness", "index_core_graphcache")
_CACHE: dict[str, dict[str, Any]] | None = None


def registry(*, refresh: bool = False) -> dict[str, dict[str, Any]]:
    global _CACHE
    if _CACHE is not None and not refresh:
        return _CACHE
    import importlib

    reg: dict[str, dict[str, Any]] = {}
    for mod_name in _INTERNAL:
        try:
            mod = importlib.import_module(f"runtime.{mod_name}")
        except ImportError:
            continue
        for name, ent in getattr(mod, "ACTIONS", {}).items():
            if callable(ent.get("handler")) and name not in reg:
                reg[name] = {"handler": ent["handler"], "style": "ctx_args", "args": ent.get("args", "{}"),
                             "desc": ent.get("desc", ""), "readonly": True, "source": mod_name}
    try:
        extra = importlib.import_module("runtime.index_extra_actions")
        table = getattr(extra, "ACTIONS", {})
    except ImportError:
        table = {}
    except Exception:  # a faulty optional module must not break the server
        table = {}
    if isinstance(table, dict):
        for name, ent in table.items():
            if not isinstance(name, str) or not isinstance(ent, dict) or not callable(ent.get("handler")) or name in reg:
                continue
            reg[name] = {"handler": ent["handler"], "style": "args_ctx", "args": str(ent.get("args") or "{}"),
                         "desc": str(ent.get("doc") or ent.get("desc") or ""), "readonly": bool(ent.get("readonly", True)),
                         "source": "index_extra_actions"}
    _CACHE = reg
    return reg


def menu_entries(builtin: set[str] | dict[str, Any]) -> dict[str, dict[str, str]]:
    return {n: {"args": e["args"], "desc": e["desc"]} for n, e in registry().items() if n not in builtin}


def call(name: str, args: dict[str, Any], env: dict[str, str] | None) -> dict[str, Any]:
    from runtime import index_mcp

    ent = registry()[name]
    try:
        ctx = index_mcp._graph_ctx(args, env)
        if ent["style"] == "ctx_args":
            return ctx if isinstance(ctx, dict) else ent["handler"](ctx, args)
        res = ent["handler"](args, None if isinstance(ctx, dict) else ctx)
        return res if isinstance(res, dict) else {"error": f"{name}: handler returned a non-object"}
    except index_mcp.AmbiguousRepositoryError:
        raise
    except Exception as exc:
        return {"error": f"{name}: {type(exc).__name__}: {str(exc)[:160]}"}

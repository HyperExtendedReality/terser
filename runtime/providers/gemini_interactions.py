"""Gemini Interactions adapter: deferred tool retrieval + lifecycle.

Offline and SDK-free: the caller injects ``transport(request: dict) -> dict``
(any callable wrapping the real client). Nothing here has been validated
against the live API; every provider field name is listed in ``ASSUMPTIONS``
and every name is overridable via ``FieldNames``.

Covers backlog items: native deferred retrieval (server-side ``tool_search`` +
``defer_loading`` + optional short descriptions), client-side retrieval mode,
and the interaction lifecycle (``previous_interaction_id``, signed steps,
retries, expiry, ``store=false``, stateless fallback).
"""
from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional

from . import capabilities
from ._common import authorize_tool, first_int

ASSUMPTIONS = {
    "tool_search_tool": "Server-side search is declared as a tool entry {'type': 'tool_search'}. REVALIDATE name/shape.",
    "defer_loading": "Per-declaration flag 'defer_loading': true. REVALIDATE.",
    "short_description": "Optional 'short_description' field on declarations (supported versions/models only). REVALIDATE.",
    "steps": "Response carries an ordered 'steps' list; function calls are steps with type 'function_call' (id, name, arguments); signed steps carry 'signature'. REVALIDATE.",
    "function_result_step": "Follow-up input step {'type':'function_result','call_id',...}. REVALIDATE.",
    "previous_interaction_id": "Chaining field 'previous_interaction_id'; response field 'id'. REVALIDATE.",
    "store": "Request field 'store' (false => no server-side retention, chaining impossible). REVALIDATE.",
    "client_search_step": "Client-side search surfaces as step type 'tool_search_call' with arguments.query and expects a 'tool_search_result' input step with declarations. REVALIDATE.",
    "mode_restrictions": "Combining server-side and client-side search in one interaction is assumed UNSUPPORTED; configurable via FieldNames.incompatible_modes.",
    "usage": "Response 'usage' with total_input_tokens / total_output_tokens / total_cached_tokens style names; see USAGE_ALIASES. REVALIDATE.",
    "expired_error": "Expired/unknown previous id is detected by caller-supplied predicate (default: status 404/410 or 'expired'/'not found' in message).",
}

USAGE_ALIASES = {
    "input": ("total_input_tokens", "input_tokens", "prompt_token_count"),
    "output": ("total_output_tokens", "output_tokens", "candidates_token_count"),
    "cached": ("total_cached_tokens", "cached_tokens", "cached_content_token_count"),
}


@dataclass
class FieldNames:
    tool_search_type: str = "tool_search"
    defer_flag: str = "defer_loading"
    short_desc: str = "short_description"
    steps: str = "steps"
    function_call_type: str = "function_call"
    function_result_type: str = "function_result"
    client_search_call_type: str = "tool_search_call"
    client_search_result_type: str = "tool_search_result"
    previous_id: str = "previous_interaction_id"
    id_key: str = "id"
    incompatible_modes: tuple = (("server", "client"),)


def normalize_usage(raw: Optional[Dict[str, Any]]) -> Dict[str, Optional[int]]:
    """Reported usage only. Missing fields stay None (unknown), never 0."""
    return {k: first_int(raw, *names) for k, names in USAGE_ALIASES.items()}


def validate_mode_combination(modes: Iterable[str], fields: Optional[FieldNames] = None) -> List[str]:
    fields = fields or FieldNames()
    active = set(modes)
    return ["modes %s cannot be combined (assumed provider restriction; configurable)" % "+".join(pair)
            for pair in fields.incompatible_modes if set(pair) <= active]


def build_tools(tools: List[Dict[str, Any]], *, mode: str, fields: Optional[FieldNames] = None,
                always_loaded: Iterable[str] = (), short_descriptions: bool = False,
                proxy_tools: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Build the FULL tools array. Call this on every turn, including function-result follow-ups.

    mode: 'native' (server search + deferred declarations), 'proxy' (Terser two-tool
    proxy declarations from ``proxy_tools``), 'eager' (everything, no deferral).
    Input declarations are deep-copied and never mutated; order is preserved.
    """
    fields = fields or FieldNames()
    if mode == "eager":
        return copy.deepcopy(tools)
    if mode == "proxy":
        return copy.deepcopy(proxy_tools or [])
    if mode != "native":
        raise ValueError("unknown mode %r" % mode)
    keep = set(always_loaded)
    out: List[Dict[str, Any]] = [{"type": fields.tool_search_type}]
    for t in tools:
        d = copy.deepcopy(t)
        if d.get("name") not in keep:
            d[fields.defer_flag] = True
        if short_descriptions and "description" in d and fields.short_desc not in d:
            first = str(d["description"]).strip().split(". ")[0]
            d[fields.short_desc] = first[:120]
        out.append(d)
    return out


def iter_steps(response: Dict[str, Any], fields: Optional[FieldNames] = None) -> List[Dict[str, Any]]:
    fields = fields or FieldNames()
    steps = response.get(fields.steps)
    return [s for s in steps if isinstance(s, dict)] if isinstance(steps, list) else []


def extract_function_calls(response: Dict[str, Any], fields: Optional[FieldNames] = None) -> List[Dict[str, Any]]:
    """Scan ALL steps (not just the last) for function calls; steps are returned by reference, unmodified."""
    fields = fields or FieldNames()
    return [s for s in iter_steps(response, fields) if s.get("type") == fields.function_call_type]


def extract_client_searches(response: Dict[str, Any], fields: Optional[FieldNames] = None) -> List[Dict[str, Any]]:
    fields = fields or FieldNames()
    return [s for s in iter_steps(response, fields) if s.get("type") == fields.client_search_call_type]


@dataclass
class ClientSideRetrieval:
    """Client-side retrieval: Terser ranks/filters declarations, provider asks via search steps.

    ``search_fn(query) -> list[declaration]`` is caller-supplied (e.g. wraps Terser's
    ranker). Candidates are namespace- and permission-filtered here. Multiple search
    calls in one response are all answered; an empty result is returned explicitly as
    an empty list (never dropped), so the model is not left waiting.
    Loaded schemas stay loaded for the whole interaction (tracked in ``loaded``).
    """
    search_fn: Callable[[str], List[Dict[str, Any]]]
    namespaces: Optional[Iterable[str]] = None
    policy: Optional[Callable[..., Any]] = None
    max_results: int = 8
    fields: FieldNames = field(default_factory=FieldNames)
    loaded: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    round_trips: int = 0

    def _permitted(self, decl: Dict[str, Any]) -> bool:
        name = decl.get("name", "")
        if self.namespaces is not None and not any(name.startswith(ns) for ns in self.namespaces):
            return False
        return authorize_tool(name, decl.get("annotations"), None, self.policy)["allowed"]

    def answer(self, response: Dict[str, Any]) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        for step in extract_client_searches(response, self.fields):
            args = step.get("arguments") or {}
            query = str(args.get("query", "")) if isinstance(args, dict) else ""
            try:
                found = list(self.search_fn(query) or [])
            except Exception:
                found = []
            decls = [copy.deepcopy(d) for d in found if self._permitted(d)][: self.max_results]
            for d in decls:
                self.loaded[d.get("name", "")] = d
            results.append({"type": self.fields.client_search_result_type,
                            "call_id": step.get(self.fields.id_key) or step.get("call_id"),
                            "declarations": decls, "empty": not decls})
        if results:
            self.round_trips += 1
        return results


def default_is_expired(exc: BaseException) -> bool:
    status = getattr(exc, "status", None) or getattr(exc, "status_code", None) or getattr(exc, "code", None)
    msg = str(exc).lower()
    return status in (404, 410) or "expired" in msg or "not found" in msg


def default_is_retryable(exc: BaseException) -> bool:
    status = getattr(exc, "status", None) or getattr(exc, "status_code", None) or getattr(exc, "code", None)
    return status in (408, 429, 500, 502, 503, 504)


@dataclass
class InteractionSession:
    """Lifecycle manager for one conversation.

    Chains with ``previous_interaction_id`` while possible; keeps a verbatim local
    transcript (signed steps untouched) so it can fall back to stateless mode when
    ``store=False``, the id is unavailable/expired, or chaining fails. Turn-scoped
    config (``system``, ``generation_config``, tools...) is RESENT on every turn
    because the API is assumed not to carry it forward (ASSUMPTIONS).
    """
    transport: Callable[[Dict[str, Any]], Dict[str, Any]]
    model: str
    store: bool = True
    max_retries: int = 2
    backoff: float = 0.5
    sleep: Callable[[float], None] = time.sleep
    is_expired: Callable[[BaseException], bool] = default_is_expired
    is_retryable: Callable[[BaseException], bool] = default_is_retryable
    fields: FieldNames = field(default_factory=FieldNames)
    previous_id: Optional[str] = None
    transcript: List[Dict[str, Any]] = field(default_factory=list)  # verbatim input+output steps
    usage_log: List[Dict[str, Optional[int]]] = field(default_factory=list)
    events: List[str] = field(default_factory=list)

    def _request(self, new_steps: List[Dict[str, Any]], turn_config: Dict[str, Any], stateless: bool) -> Dict[str, Any]:
        req: Dict[str, Any] = {"model": self.model, "store": self.store}
        req.update(copy.deepcopy(turn_config))  # tools, system, generation config: every turn
        if stateless or not self.previous_id:
            req["input"] = copy.deepcopy(self.transcript + new_steps)
        else:
            req[self.fields.previous_id] = self.previous_id
            req["input"] = copy.deepcopy(new_steps)
        return req

    def _send(self, req: Dict[str, Any]) -> Dict[str, Any]:
        attempt = 0
        while True:
            try:
                return self.transport(req)
            except Exception as exc:
                if self.is_expired(exc) or attempt >= self.max_retries or not self.is_retryable(exc):
                    raise
                self.events.append("retry:%d" % (attempt + 1))
                self.sleep(self.backoff * (2 ** attempt))
                attempt += 1

    def send(self, new_steps: List[Dict[str, Any]], turn_config: Dict[str, Any]) -> Dict[str, Any]:
        """Send new input steps (user text or function results) with full turn config."""
        chain = self.store and bool(self.previous_id)
        try:
            resp = self._send(self._request(new_steps, turn_config, stateless=not chain))
        except Exception as exc:
            if chain and self.is_expired(exc):
                self.events.append("chain_expired:stateless_fallback")
                self.previous_id = None
                resp = self._send(self._request(new_steps, turn_config, stateless=True))
            else:
                raise
        self.transcript.extend(copy.deepcopy(new_steps))
        self.transcript.extend(copy.deepcopy(iter_steps(resp, self.fields)))  # signed steps kept verbatim
        rid = resp.get(self.fields.id_key)
        self.previous_id = rid if (self.store and rid) else None
        if not self.store:
            self.events.append("store_false:stateless")
        self.usage_log.append(normalize_usage(resp.get("usage")))
        return resp

    def function_results(self, response: Dict[str, Any], executor: Callable[[Dict[str, Any]], Any],
                         turn_config: Dict[str, Any], *, annotations: Optional[Dict[str, Dict[str, Any]]] = None,
                         policy: Optional[Callable[..., Any]] = None) -> Optional[Dict[str, Any]]:
        """Run every function call found in ANY step (authorized only) and send results."""
        calls = extract_function_calls(response, self.fields)
        if not calls:
            return None
        out = []
        for c in calls:
            name = c.get("name", "")
            verdict = authorize_tool(name, (annotations or {}).get(name), c.get("arguments"), policy)
            if verdict["allowed"]:
                try:
                    payload, err = executor(c), False
                except Exception as exc:
                    payload, err = "tool error: %s" % type(exc).__name__, True
            else:
                payload, err = "denied: " + verdict["reason"], True
            out.append({"type": self.fields.function_result_type, "call_id": c.get(self.fields.id_key) or c.get("call_id"),
                        "name": name, "result": payload, "is_error": err})
        return self.send(out, turn_config)

    def total_reported_usage(self) -> Dict[str, Optional[int]]:
        tot: Dict[str, Optional[int]] = {}
        for k in USAGE_ALIASES:
            vals = [u[k] for u in self.usage_log if u.get(k) is not None]
            tot[k] = sum(vals) if vals else None
        return tot


def plan_tool_mode(provider_model: str, *, client: Any = None, config: Optional[Dict[str, Any]] = None,
                   overrides: Optional[Dict[str, Dict[str, bool]]] = None, proxy_available: bool = True,
                   client_side: bool = False) -> Dict[str, Any]:
    """Pick native / proxy / eager and flag mode-combination problems."""
    feature = "client_tool_search" if client_side else "tool_search"
    sel = capabilities.choose_tool_mode("gemini", provider_model, client=client, config=config,
                                        overrides=overrides, proxy_available=proxy_available, feature=feature)
    sel["warnings"] = validate_mode_combination(["client"] if client_side else ["server"])
    return sel

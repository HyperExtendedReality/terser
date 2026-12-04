"""Optional process-local, advisory retrieval delivery accounting.

Counts are estimates for response text, not provider usage. No source text is
stored. The caller must provide a session identity; sessions expire at process
exit and are bounded to prevent unbounded memory use.
"""
from collections import OrderedDict
from threading import Lock

from runtime.config import estimate_tokens

_LOCK = Lock()
_SESSIONS = OrderedDict()
_MAX_SESSIONS = 256


def validate(session_id: str, budget: int, reset: bool = False) -> None:
    if not isinstance(session_id, str) or not session_id or len(session_id) > 256:
        raise ValueError("retrieval budget requires a nonempty session_id of at most 256 characters")
    if type(budget) is not int or not 1 <= budget <= 100_000_000:
        raise ValueError("session_retrieval_budget must be an integer between 1 and 100000000")
    if type(reset) is not bool:
        raise ValueError("reset_retrieval_budget must be a boolean")


def record(session_id: str, action: str, text: str, budget: int, *, reset: bool = False) -> dict:
    validate(session_id, budget, reset)
    tokens = estimate_tokens(text)
    with _LOCK:
        if reset:
            _SESSIONS.pop(session_id, None)
        state = _SESSIONS.pop(session_id, {"total": 0, "operations": {}})
        state["total"] += tokens
        state["operations"][action] = state["operations"].get(action, 0) + tokens
        _SESSIONS[session_id] = state
        while len(_SESSIONS) > _MAX_SESSIONS:
            _SESSIONS.popitem(last=False)
        return {"estimated_response_tokens": tokens, "estimated_session_tokens": state["total"],
                "budget": budget, "exceeded": state["total"] > budget,
                "by_operation": dict(state["operations"]), "scope": "this server process",
                "measurement": "local text estimate; not provider usage"}

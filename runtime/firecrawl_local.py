"""Optional loopback-only Firecrawl Local backend for ``fetch_and_index``.

Firecrawl Local (``cargo install firecrawl-local``) is a single binary that serves the
Firecrawl v2 API on ``127.0.0.1:3002``. When it is reachable, ``fetch_and_index`` asks it
for main-content Markdown (JS-rendered pages included, if Chrome is installed) instead of
running the built-in HTML parser. Any failure returns ``None`` and the caller falls back to
the built-in ``urllib`` path, so this module can never make a fetch worse.

Local-only guarantees:
* the endpoint must be a loopback host (``127.0.0.1``, ``localhost``, ``::1``); anything else
  is ignored, so a URL is never sent to a remote Firecrawl service;
* proxies are bypassed for the loopback call;
* a server started here gets ``FIRECRAWL_CLOUD=off`` (no cloud search or blocked-page
  fallback) and Terser never sets an API key;
* results whose ``source`` is ``firecrawl-cloud`` or that are ``blocked`` are discarded.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

DEFAULT_URL = "http://127.0.0.1:3002"
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_PROBE_TIMEOUT_S = 0.6
_SCRAPE_TIMEOUT_S = 30
_START_WAIT_S = 6.0
_DOWN_TTL_S = 120.0
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024

# Per-process memo: avoids probing/spawning on every fetch when the server is absent.
_state: dict[str, float] = {"down_until": 0.0}
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def reset_state() -> None:
    _state["down_until"] = 0.0


def endpoint(url: str | None = None) -> str | None:
    """Return a normalized loopback base URL, or None if ``url`` is not loopback http."""
    raw = (url or DEFAULT_URL).strip().rstrip("/")
    try:
        parts = urlsplit(raw)
        host = (parts.hostname or "").lower()
        if parts.scheme != "http" or host not in _LOOPBACK or parts.username or parts.password:
            return None
        return f"http://{parts.netloc}"
    except ValueError:
        return None


def _headers(env: dict[str, str]) -> dict[str, str]:
    h = {"Content-Type": "application/json", "Accept": "application/json"}
    token = (env.get("FIRECRAWL_LOCAL_TOKEN") or "").strip()
    if token:  # only needed when the user bound the server to a non-default host
        h["Authorization"] = "Bearer " + token
    return h


def is_up(base: str, timeout: float = _PROBE_TIMEOUT_S) -> bool:
    try:
        with _opener.open(base + "/health", timeout=timeout) as resp:  # noqa: S310 - loopback http only
            return 200 <= resp.status < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


def binary(env: dict[str, str] | None = None) -> str | None:
    env = env if env is not None else os.environ
    explicit = (env.get("TERSER_FIRECRAWL_BIN") or "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    found = shutil.which("firecrawl-local", path=env.get("PATH"))
    if found:
        return found
    cargo_home = Path(env.get("CARGO_HOME") or Path.home() / ".cargo")
    for name in ("firecrawl-local.exe", "firecrawl-local"):
        cand = cargo_home / "bin" / name
        if cand.is_file():
            return str(cand)
    return None


def _spawn(exe: str, env: dict[str, str]) -> bool:
    child = dict(env)
    child["FIRECRAWL_CLOUD"] = "off"
    child.pop("FIRECRAWL_API_KEY", None)
    kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                              "stderr": subprocess.DEVNULL, "env": child}
    if sys.platform == "win32":
        kwargs["creationflags"] = (getattr(subprocess, "CREATE_NO_WINDOW", 0)
                                   | getattr(subprocess, "DETACHED_PROCESS", 0)
                                   | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen([exe, "serve"], **kwargs)  # noqa: S603 - fixed argv, no shell
        return True
    except OSError:
        return False


def ensure_running(cfg: dict[str, Any], env: dict[str, str] | None = None) -> str | None:
    """Return the base URL of a reachable local server, starting one if allowed."""
    env = env if env is not None else os.environ
    if time.monotonic() < _state["down_until"]:
        return None
    base = endpoint(str(cfg.get("web_fetch_firecrawl_url") or env.get("TERSER_FIRECRAWL_URL") or DEFAULT_URL))
    if base is None:
        _state["down_until"] = time.monotonic() + _DOWN_TTL_S
        return None
    if is_up(base):
        return base
    exe = binary(env)
    # The binary's flags for a custom port are not assumed; only the default port is auto-started.
    if cfg.get("web_fetch_firecrawl_autostart", True) and exe and base == DEFAULT_URL and _spawn(exe, env):
        deadline = time.monotonic() + _START_WAIT_S
        while time.monotonic() < deadline:
            time.sleep(0.25)
            if is_up(base, timeout=1.0):
                return base
    _state["down_until"] = time.monotonic() + _DOWN_TTL_S
    return None


def _post(base: str, payload: dict[str, Any], env: dict[str, str]) -> dict[str, Any] | None:
    req = urllib.request.Request(base + "/v2/scrape", data=json.dumps(payload).encode(),
                                 headers=_headers(env), method="POST")
    try:
        with _opener.open(req, timeout=_SCRAPE_TIMEOUT_S) as resp:  # noqa: S310 - loopback http only
            data = json.loads(resp.read(_MAX_RESPONSE_BYTES).decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        exc.close()
        return {"_http": exc.code}
    except (urllib.error.URLError, OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def scrape(url: str, base: str, env: dict[str, str] | None = None) -> dict[str, Any] | None:
    """Scrape ``url`` through the local server; return ``{"markdown", "title", "status"}`` or None."""
    env = env if env is not None else os.environ
    payload: dict[str, Any] = {"url": url, "formats": ["markdown"], "onlyMainContent": True}
    data = _post(base, payload, env)
    if data and data.get("_http") == 400:  # older/stricter builds may reject optional params
        data = _post(base, {"url": url, "formats": ["markdown"]}, env)
    if not data or data.get("_http") or data.get("success") is False:
        return None
    body = data.get("data") if isinstance(data.get("data"), dict) else data
    meta = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
    if body.get("blocked") or body.get("source") == "firecrawl-cloud":
        return None
    status = meta.get("statusCode")
    if isinstance(status, int) and status >= 400:
        return None
    markdown = body.get("markdown")
    if not isinstance(markdown, str) or not markdown.strip():
        return None
    title = meta.get("title")
    return {"markdown": markdown, "title": title if isinstance(title, str) else "",
            "status": status if isinstance(status, int) else 200}


def status(cfg: dict[str, Any], env: dict[str, str] | None = None) -> dict[str, Any]:
    """Read-only facts for ``terse doctor`` (never starts a server)."""
    env = env if env is not None else os.environ
    base = endpoint(str(cfg.get("web_fetch_firecrawl_url") or env.get("TERSER_FIRECRAWL_URL") or DEFAULT_URL))
    return {
        "backend": str(cfg.get("web_fetch_backend") or "auto"),
        "endpoint": base,
        "binary": binary(env),
        "running": bool(base and is_up(base)),
        "cloud_off": (env.get("FIRECRAWL_CLOUD") or "").strip().lower() == "off",
        "chrome": bool(env.get("FIRECRAWL_CHROME_PATH") or any(
            shutil.which(n) for n in ("chrome", "chromium", "chromium-browser", "google-chrome", "msedge"))),
    }

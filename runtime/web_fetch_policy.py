"""Destination policy and redirect handling for ``fetch_and_index``.

Every hop (the initial URL and each redirect) is validated *before* connecting:
http(s) only, host resolved locally, and every resolved address must be public unless the
host or address is on the explicit allow-list (config ``web_fetch_allow_private`` /
``TERSER_WEB_FETCH_ALLOW_PRIVATE``: comma-separated hostnames, ``.suffix`` patterns,
IPs or CIDRs). Private access is not assumed unauthorized, but it is never implicit.

DNS rebinding: the address that passed validation is the address connected to (the
connection is pinned; TLS still verifies the original hostname), so a second DNS answer
cannot redirect the connection. When an HTTP(S) proxy applies to the URL the proxy
resolves and connects, so pinning is impossible: the host is still checked locally,
the result is flagged ``destination_verified=False`` and redirects stay per-hop.
Redirects are followed manually, at most ``max_redirects`` (default 5); credentials
are never sent. Diagnostics must use ``display_url`` (userinfo/query/fragment masked).
"""
from __future__ import annotations

import functools
import http.client
import ipaddress
import os
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

MAX_REDIRECTS = 5
_REDIRECT_CODES = (301, 302, 303, 307, 308)
Resolver = Callable[[str, int], "list[str]"]


class FetchBlocked(Exception):
    """Destination refused by policy; ``str(exc)`` is safe to show (no URL included)."""


@dataclass
class FetchPolicy:
    allow_hosts: frozenset = frozenset()
    allow_suffixes: tuple = ()
    allow_nets: tuple = ()
    max_redirects: int = MAX_REDIRECTS

    def host_allowed(self, host: str, ips: "list[Any]") -> bool:
        h = host.lower().rstrip(".")
        if h in self.allow_hosts or any(h.endswith(s) for s in self.allow_suffixes):
            return True
        return bool(ips) and all(
            any(ip in net for net in self.allow_nets) or str(ip) in self.allow_hosts for ip in ips
        )


def load_policy(env: "dict[str, str] | None" = None) -> FetchPolicy:
    src = env if env is not None else os.environ
    raw: Any = src.get("TERSER_WEB_FETCH_ALLOW_PRIVATE")
    if raw is None:
        try:
            from runtime.config import load_config

            raw = load_config(env).get("web_fetch_allow_private") or ""
        except Exception:
            raw = ""
    items = raw if isinstance(raw, (list, tuple)) else str(raw).split(",")
    hosts, suffixes, nets = set(), [], []
    for item in (str(i).strip().lower() for i in items):
        if not item:
            continue
        if item.startswith("."):
            suffixes.append(item)
            continue
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
            continue
        except ValueError:
            pass
        hosts.add(item.rstrip("."))
    return FetchPolicy(frozenset(hosts), tuple(suffixes), tuple(nets))


def default_resolver(host: str, port: int) -> "list[str]":
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(i[4][0]).split("%")[0] for i in infos))


def classify(ip: Any) -> str:
    """Return ``public`` or the reason an address is not (loopback, private, link-local ...)."""
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    if ip.is_loopback:
        return "loopback"
    if ip.is_link_local:
        return "link-local"
    if ip.is_unspecified:
        return "unspecified"
    if ip.is_multicast:
        return "multicast"
    if ip.is_private:
        return "private"
    if ip.is_reserved or not ip.is_global:
        return "reserved"
    return "public"


def validate_destination(url: str, policy: FetchPolicy, resolver: "Resolver | None" = None) -> "tuple[str, str, bool]":
    """Return ``(host, pinned_ip, public)`` or raise ``FetchBlocked``."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError:
        raise FetchBlocked("invalid URL")
    if parts.scheme.lower() not in ("http", "https") or not host:
        raise FetchBlocked("only http(s) URLs are allowed")
    try:
        addrs = (resolver or default_resolver)(host, port)
    except (OSError, ValueError):
        raise FetchBlocked("host did not resolve")
    ips = []
    for a in addrs:
        try:
            ips.append(ipaddress.ip_address(a))
        except ValueError:
            raise FetchBlocked("unparseable address")
    if not ips:
        raise FetchBlocked("host did not resolve")
    bad = sorted({classify(i) for i in ips} - {"public"})
    if bad and not policy.host_allowed(host, ips):
        raise FetchBlocked(f"destination is {'/'.join(bad)} and not on the allow-list")
    return host, str(ips[0]), not bad


def _proxy_for(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return bool(urllib.request.getproxies().get(parts.scheme.lower())) and not urllib.request.proxy_bypass(parts.hostname or "")
    except Exception:
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a: Any, **k: Any) -> None:  # type: ignore[override]
        return None


def _conn_classes(pinned: str) -> "tuple[type, type]":
    class PinnedHTTP(http.client.HTTPConnection):
        def connect(self) -> None:
            self.sock = socket.create_connection((pinned, self.port), self.timeout)

    class PinnedHTTPS(http.client.HTTPSConnection):
        def connect(self) -> None:
            sock = socket.create_connection((pinned, self.port), self.timeout)
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)  # type: ignore[attr-defined]

    return PinnedHTTP, PinnedHTTPS


def open_hop(req: Any, pinned_ip: "str | None", timeout: float, proxied: bool) -> Any:
    """Open one request without following redirects; connect to ``pinned_ip`` when given."""
    handlers: "list[Any]" = [_NoRedirect()]
    if pinned_ip and not proxied:
        http_cls, https_cls = _conn_classes(pinned_ip)

        class H(urllib.request.HTTPHandler):
            def http_open(self, r: Any) -> Any:
                return self.do_open(http_cls, r)

        class S(urllib.request.HTTPSHandler):
            def https_open(self, r: Any) -> Any:
                return self.do_open(https_cls, r, context=self._context if hasattr(self, "_context") else None)

        handlers += [H(), S()]
    if not proxied:
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers).open(req, timeout=timeout)


@dataclass
class FetchResult:
    resp: Any
    url: str
    hops: int = 0
    destination_verified: bool = True
    public: bool = True
    redirects: "list[str]" = field(default_factory=list)


def fetch_with_policy(
    url: str, *, headers: "dict[str, str]", timeout: float, policy: FetchPolicy,
    resolver: "Resolver | None" = None, display: "Callable[[str], str] | None" = None,
) -> FetchResult:
    """Open ``url`` following up to ``policy.max_redirects`` validated redirects.

    The returned response is open; the caller reads and closes it. ``FetchBlocked`` and
    ``urllib.error`` exceptions propagate; never include raw URLs when reporting them.
    """
    current = url
    shown = display or (lambda u: u)
    seen: "list[str]" = []
    for hop in range(policy.max_redirects + 1):
        host, ip, public = validate_destination(current, policy, resolver)
        proxied = _proxy_for(current)
        req = urllib.request.Request(current, headers=headers)
        try:
            resp = open_hop(req, ip, timeout, proxied)
        except urllib.error.HTTPError as exc:
            code = exc.code
            loc = exc.headers.get("Location") if exc.headers else None
            exc.close()
            if code in _REDIRECT_CODES and loc:
                current = urljoin(current, loc)
                seen.append(shown(current))
                continue
            raise
        return FetchResult(resp, current, hop, not proxied, public, seen)
    raise FetchBlocked(f"too many redirects (limit {policy.max_redirects})")

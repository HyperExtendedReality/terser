"""``fetch_and_index``: fetch a page once, keep it searchable, return only what was asked.

Works on every host, because it is a ``terser-index`` action rather than a hook on the
host's own fetch tool. The page is converted to Markdown-ish text (headings kept),
archived in ``~/.terser/sandbox.db`` (secrets redacted, 7-day TTL), and the reply is the
heading outline with archive line numbers plus either the BM25 sections matching
``query`` or the first part of the page. Follow-ups use ``search_sandbox`` /
``expand_sandbox`` with the returned ``archive_id`` and cost no new request.

This is the one Terser feature that makes a network request, and only when the agent
calls it with a URL. http(s) only, 20 s timeout, 5 MB cap, no cookies or credentials.
"""
from __future__ import annotations

import hashlib
import os
import re
from html.parser import HTMLParser
from typing import Any

_MAX_BYTES = 5 * 1024 * 1024
_TIMEOUT_S = 20
_HEAD_CHARS = 3000
_MD_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")


def _display_url(url: str) -> str:
    """Remove credentials and query/fragment data from URLs used in diagnostics.

    Treat every query value as sensitive: provider-specific credential names are
    not enumerable, and even an otherwise innocuous parameter can contain one.
    """
    from urllib.parse import urlsplit, urlunsplit

    try:
        parsed = urlsplit(url)
        authority = parsed.netloc.rsplit("@", 1)[-1]
        if not authority or parsed.scheme.lower() not in ("http", "https"):
            return "[invalid URL]"
        return urlunsplit((parsed.scheme, authority, parsed.path,
                           "[redacted]" if parsed.query else "",
                           "[redacted]" if parsed.fragment else ""))
    except ValueError:
        return "[invalid URL]"


class _PageText(HTMLParser):
    """Conservative text extraction; HTMLParser also tolerates malformed markup."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0
        self.pre = 0
        self.links: list[tuple[int, str]] = []
        self.lists = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript", "template"}:
            self.hidden += 1
        if self.hidden:
            return
        if re.fullmatch(r"h[1-6]", tag):
            self.parts.append("\n\n" + "#" * int(tag[1]) + " ")
        elif tag == "pre":
            self.pre += 1
            self.parts.append("\n\n```\n")
        elif tag == "br":
            self.parts.append("\n")
        elif tag in {"ul", "ol"}:
            self.lists += 1
        elif tag == "code" and not self.pre:
            self.parts.append("`")
        elif tag == "img":
            alt = (dict(attrs).get("alt") or "").strip()
            if alt:
                self.parts.append(f"[image: {alt[:120]}]")
        elif tag == "blockquote":
            self.parts.append("\n> ")
        elif tag in {"p", "div", "section", "article", "li", "tr"}:
            self.parts.append("\n")
            if tag == "li":
                self.parts.append("  " * max(0, self.lists - 1) + "- ")
        elif tag in {"td", "th"}:
            self.parts.append(" | ")
        elif tag == "a":
            href = dict(attrs).get("href") or ""
            # Query strings and fragments can contain credentials, even in relative URLs.
            from urllib.parse import urlsplit, urlunsplit
            try:
                parsed = urlsplit(href)
                if parsed.scheme.lower() in ("http", "https"):
                    href = _display_url(href)
                elif not parsed.scheme and not parsed.netloc:
                    href = urlunsplit(("", "", parsed.path, "[redacted]" if parsed.query else "", ""))
                else:
                    href = ""
            except ValueError:
                href = ""
            self.links.append((len(self.parts), href))

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript", "template"} and self.hidden:
            self.hidden -= 1
            return
        if self.hidden:
            return
        if tag == "pre" and self.pre:
            self.pre -= 1
            self.parts.append("\n```\n")
        elif tag in {"ul", "ol"} and self.lists:
            self.lists -= 1
        elif tag == "code" and not self.pre:
            self.parts.append("`")
        elif tag == "a" and self.links:
            start, href = self.links.pop()
            if href and any(p.strip() for p in self.parts[start:]):
                self.parts.append(" (" + href + ")")
        elif tag in {"p", "div", "section", "article", "li", "tr"} or re.fullmatch(r"h[1-6]", tag):
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data if self.pre else re.sub(r"\s+", " ", data))


def _to_text(body: str, content_type: str) -> str:
    media_type = content_type.split(";", 1)[0].strip().lower()
    is_html = media_type in {"text/html", "application/xhtml+xml"}
    # Only sniff when the server did not identify a textual format. JSON,
    # Markdown and plain text can legitimately contain HTML-like strings.
    if not is_html and not (media_type in {"", "application/octet-stream"} and
                            re.search(r"(?i)<html|<body|<div|<p\b", body[:4096])):
        return body
    parser = _PageText()
    parser.feed(body)
    parser.close()
    # Do not collapse blank lines globally: they may be significant in <pre>.
    return "".join(parser.parts).strip()


def _resolve(host: str, port: int) -> list[str]:
    """Module-level resolver hook (patchable in tests)."""
    from runtime import web_fetch_policy

    return web_fetch_policy.default_resolver(host, port)


_BINARY_PREFIXES = ("image/", "audio/", "video/", "font/")
_BINARY_TYPES = ("application/pdf", "application/zip", "application/octet-stream", "application/gzip", "application/x-")
_META_CHARSET_RE = re.compile(rb"(?i)<meta[^>]+charset\s*=\s*[\"']?\s*([A-Za-z0-9_.:-]+)")


def _is_binary(ctype: str, raw: bytes) -> bool:
    base = ctype.split(";")[0].strip()
    if base.startswith(_BINARY_PREFIXES) or base.startswith(_BINARY_TYPES):
        return True
    return b"\x00" in raw[:4096] and "text" not in base and "json" not in base and "xml" not in base


def _decode(raw: bytes, charset: str, ctype: str) -> str:
    """Decode with the header charset, else a <meta charset> sniff, else UTF-8 (BOM aware)."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace")
    name = charset
    if not name and "html" in ctype:
        m = _META_CHARSET_RE.search(raw[:4096])
        name = m.group(1).decode("ascii", errors="ignore") if m else ""
    try:
        return raw.decode(name or "utf-8", errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _looks_client_rendered(body: str, text: str) -> bool:
    """Heuristic only: little visible text plus script bundles or an empty app root."""
    if len(text.strip()) >= 200:
        return False
    return bool(
        re.search(r"(?i)<script", body)
        or re.search(r"(?i)<div[^>]+id=[\"'](?:root|app|__next|__nuxt)[\"']", body)
        or re.search(r"(?i)enable javascript|requires javascript", body)
    )


def _outline(text: str, limit: int = 50) -> list[str]:
    out = []
    for no, line in enumerate(text.splitlines(), start=1):
        m = _MD_HEADING_RE.match(line)
        if m:
            out.append(f"L{no} {'  ' * (len(m.group(1)) - 1)}{m.group(2)[:100]}")
            if len(out) >= limit:
                out.append("...")
                break
    return out


def _try_firecrawl(url: str, env: dict[str, str] | None) -> dict[str, Any] | None:
    """Local Firecrawl Markdown for ``url``, or None to use the built-in fetcher."""
    from runtime import config, firecrawl_local

    cfg = config.load_config(env)
    src = env if env is not None else os.environ
    mode = str(src.get("TERSER_WEB_FETCH_BACKEND") or cfg.get("web_fetch_backend") or "auto").strip().lower()
    if mode == "urllib":
        return None
    base = firecrawl_local.ensure_running(cfg, env)
    return firecrawl_local.scrape(url, base, env) if base else None


def fetch_and_index(args: dict[str, Any], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    import urllib.error
    import urllib.request

    from runtime import context_sandbox
    from runtime.config import record_savings

    url = str(args.get("url") or "").strip()
    if not re.match(r"(?i)^https?://[^\s/]+", url):
        return {"error": "Provide an http(s) `url`."}
    from runtime import web_fetch_policy as wfp

    policy = wfp.load_policy(env)
    try:
        # Validate the initial destination before any backend sees the URL. A local
        # Firecrawl server follows redirects itself, so it is only offered URLs that pass.
        wfp.validate_destination(url, policy, _resolve)
    except wfp.FetchBlocked as exc:
        return {"error": f"Fetch refused for {_display_url(url)}: {exc}."}
    backend = "urllib"
    verified = True
    redirects: list[str] = []
    fc = _try_firecrawl(url, env)
    if fc:
        backend = "firecrawl"
        verified = False  # redirects/destinations are followed inside the Firecrawl server
        text = fc["markdown"][:_MAX_BYTES]
        body = text
        raw_len = len(text)
        truncated = len(fc["markdown"]) > _MAX_BYTES
        final_url = url
        ctype = "text/markdown"
        raw = text.encode("utf-8", errors="replace")
        # The raw HTML size is unknown here, so savings count only archive-vs-served bytes.
        baseline_len = raw_len
    else:
        try:
            result = wfp.fetch_with_policy(
                url, headers={"User-Agent": "terser-fetch/1.2", "Accept": "text/html,text/plain,text/markdown,application/json;q=0.9,*/*;q=0.5"},
                timeout=_TIMEOUT_S, policy=policy, resolver=_resolve, display=_display_url)
            with result.resp as resp:
                raw = resp.read(_MAX_BYTES + 1)
                ctype = str(resp.headers.get("Content-Type") or "").lower()
                charset = resp.headers.get_content_charset() or ""
                final_url = result.url
                try:
                    final_url = resp.geturl() or result.url
                except Exception:
                    pass
            verified = result.destination_verified
            redirects = result.redirects
        except wfp.FetchBlocked as exc:
            return {"error": f"Fetch refused for {_display_url(url)}: {exc}."}
        except urllib.error.HTTPError as exc:
            return {"error": f"HTTP {exc.code} for {_display_url(url)}"}
        except (urllib.error.URLError, OSError, ValueError) as exc:
            # Exception messages can themselves contain request or redirect URLs.
            return {"error": f"Fetch failed for {_display_url(url)} ({type(exc).__name__})."}
        if _is_binary(ctype, raw):
            return {"error": f"Non-text content ({ctype.split(';')[0] or 'unknown type'}) from {_display_url(url)} was not archived."}
        truncated = len(raw) > _MAX_BYTES
        body = _decode(raw[:_MAX_BYTES], charset, ctype)
        text = _to_text(body, ctype)
        raw_len = baseline_len = len(raw)
    display_url = _display_url(str(final_url))
    aid = context_sandbox.store_output(text, command=f"web:{display_url[:180]}", env=env)
    if not aid:
        return {"error": "Fetched, but archiving into sandbox.db failed."}
    query = str(args.get("query") or "").strip()
    limit = max(1, min(10, int(args.get("limit") or 4)))
    matched = context_sandbox.query_output(aid, query, limit=limit, env=env) if query else None
    if matched:
        body_out = matched
    else:
        body_out = text[:_HEAD_CHARS]
        cut = body_out.rfind("\n")
        if len(text) > _HEAD_CHARS and cut > _HEAD_CHARS // 2:
            body_out = body_out[:cut]
    served_len = len(body_out) + 400
    if baseline_len > served_len:
        record_savings("web_archive", baseline_len, served_len, host="mcp",
                       detail=f"{backend}:{display_url}"[:60], env=env)
    return {
        "backend": backend,
        "url": display_url,
        "archive_id": aid,
        "lines": len(text.splitlines()),
        "chars": len(text),
        "truncated": truncated,
        "transformed": text != body,
        "archive_description": "Sanitized extracted text; not byte-exact source" + ("; source was truncated" if truncated else ""),
        "possibly_client_rendered": _looks_client_rendered(body, text),
        "destination_verified": verified,
        "redirects": redirects[:10],
        "content_type": ctype.split(";")[0].strip(),
        "source_bytes": raw_len,
        "source_sha256": hashlib.sha256(raw[:_MAX_BYTES]).hexdigest(),
        "outline": _outline(text),
        "body": body_out,
        "matched": bool(matched),
        "hint": context_sandbox.retrieval_hint(aid, env=env),
    }


def format_response(p: dict[str, Any]) -> str:
    via = " via firecrawl-local" if p.get("backend") == "firecrawl" else ""
    head = f"{p['url']}{via} -> archive {p['archive_id']} ({p['lines']} lines, {p['chars']} chars{', truncated at 5 MB' if p.get('truncated') else ''})"
    parts = [head, str(p.get("archive_description") or "")]
    if p.get("possibly_client_rendered"):
        parts.append("Page text is sparse and may require client-side rendering.")
    if p.get("outline"):
        parts.append("Sections:\n" + "\n".join(p["outline"]))
    parts.append(("Matching sections:\n" if p.get("matched") else "Start of page:\n") + str(p.get("body") or ""))
    parts.append(str(p.get("hint") or ""))
    return "\n\n".join(x for x in parts if x)

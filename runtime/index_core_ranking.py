"""Identifier-aware lexical symbol ranking (BM25 + IDF + fuzzy fallback + optional prior).

Replaces the SQL ``LIKE`` 3/1 score for ``search_symbols`` while keeping its public
shape.  Everything here is deterministic and stdlib-only:

* camelCase / snake_case / digit / acronym splitting (``native_kernels`` when present),
* BM25F-style field weighting (name > qualified name > signature/path > doc),
* IDF from corpus document frequencies (the whole table when the caller supplies
  them, otherwise the candidate set),
* exact-name pins first (id, qualified name, exact simple name),
* a low-score fuzzy fallback (bounded edit distance on identifier tokens),
* an optional importance prior (file-level PageRank from ``repo_map._pagerank``),
* a confidence/gap signal so callers can tell a clear winner from a coin flip.

Also holds the opt-in semantic-retrieval *interface* (item 268) and the embedding
drift canary *record* (item 180).  No model is downloaded or run here.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections import Counter
from typing import Any, Callable, Iterable

_SPLIT_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
_WORD_RE = re.compile(r"[A-Za-z0-9]+")

FIELD_WEIGHTS = {"name": 3.0, "qualified_name": 1.5, "signature": 1.0, "file": 0.8, "doc": 0.5}
K1, B = 1.2, 0.75
MAX_FUZZY_VOCAB = 50_000
FUZZY_PENALTY = 0.5
PRIOR_WEIGHT = 0.25


def split_identifier(name: str) -> list[str]:
    """Lowercase identifier parts (``parseHTTPResponse2`` -> parse, http, response, 2)."""
    try:  # Rust kernel when the bridge exists; identical contract.
        from runtime import native_kernels

        fn = getattr(native_kernels, "split_identifier", None)
        if fn is not None:
            return list(fn(name))
    except (ImportError, AttributeError):
        pass
    except Exception:  # pragma: no cover - kernel failure must not break search
        pass
    return _split_identifier_py(name)


def _split_identifier_py(name: str) -> list[str]:
    parts: list[str] = []
    for chunk in _WORD_RE.findall(name or ""):
        parts.extend(m.group(0).lower() for m in _SPLIT_RE.finditer(chunk))
    return parts


def tokens_of(text: str) -> list[str]:
    """Split text into identifier parts, also keeping the whole lowercase word."""
    out: list[str] = []
    for word in _WORD_RE.findall(text or ""):
        low = word.lower()
        parts = split_identifier(word)
        out.extend(parts)
        if len(parts) > 1:
            out.append(low)
    return out


def query_tokens(terms: Iterable[str]) -> list[str]:
    seen: list[str] = []
    for term in terms:
        for tok in tokens_of(term):
            if tok not in seen:
                seen.append(tok)
    return seen


def _field_tf(row: dict[str, Any]) -> tuple[Counter, float]:
    tf: Counter = Counter()
    length = 0.0
    for field, weight in FIELD_WEIGHTS.items():
        toks = tokens_of(str(row.get(field) or ""))
        for tok in toks:
            tf[tok] += weight
        length += weight * len(toks)
    return tf, max(length, 1.0)


def _field_tfs(rows: list[dict[str, Any]]) -> list[tuple[Counter, float]]:
    """``[_field_tf(r) for r in rows]``, batched through the Rust kernel when it is worth it."""
    try:
        from runtime import native_kernels

        if len(rows) >= 64 and native_kernels.native_available():
            fields = list(FIELD_WEIGHTS)
            res = native_kernels.tokenize_rows(
                [[str(r.get(f) or "") for f in fields] for r in rows], list(FIELD_WEIGHTS.values()))
            if native_kernels.last_backend("tokenize_rows") == "rust":
                return [(tf, max(length, 1.0)) for tf, length in res]  # type: ignore[misc]
    except Exception:  # pragma: no cover - kernel failure must not break search
        pass
    return [_field_tf(r) for r in rows]


def edit_distance(a: str, b: str, limit: int) -> int:
    """Damerau-Levenshtein (optimal string alignment), early-out above ``limit``."""
    if a == b:
        return 0
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev2: list[int] | None = None
    prev = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if prev2 is not None and i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        if min(cur) > limit:
            return limit + 1
        prev2, prev = prev, cur
    return prev[-1]


def _max_typos(token: str) -> int:
    return 0 if len(token) < 4 else (1 if len(token) < 8 else 2)


def fuzzy_expand(tokens: list[str], vocab: Iterable[str]) -> dict[str, list[str]]:
    """Map each query token missing from ``vocab`` to near vocabulary tokens (sorted, bounded)."""
    vocab_set = set(vocab)
    try:  # batched Rust kernel for large vocabularies; identical result
        from runtime import native_kernels

        return native_kernels.fuzzy_expand(tokens, vocab_set)
    except Exception:  # pragma: no cover - kernel failure must not break search
        pass
    out: dict[str, list[str]] = {}
    for tok in tokens:
        if tok in vocab_set or len(tok) < 4:
            continue
        lim = _max_typos(tok)
        near = sorted(v for v in vocab_set if edit_distance(tok, v, lim) <= lim)
        if near:
            out[tok] = near[:5]
    return out


def idf(df: int, n_docs: int) -> float:
    return math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))


def rank_rows(
    terms: list[str], rows: list[dict[str, Any]], *, limit: int = 20,
    df: dict[str, int] | None = None, n_docs: int | None = None,
    prior: dict[str, float] | None = None, vocab: Iterable[str] | None = None,
    raw_query: str = "",
) -> dict[str, Any]:
    """Rank candidate symbol rows.  Returns ``{"rows", "scores", "confidence", "gap", "fuzzy"}``.

    ``df``/``n_docs`` are corpus statistics; without them IDF is computed over ``rows``.
    ``prior`` maps symbol id -> importance in [0, 1].  Ties break on (file, start_line, id).
    """
    qtoks = query_tokens(terms)
    exact_keys = {t.lower() for t in terms} | ({raw_query.strip().lower()} if raw_query.strip() else set())
    docs = _field_tfs(rows)
    if df is None or n_docs is None:
        counter: Counter = Counter()
        for tf, _ in docs:
            counter.update(tf.keys())
        df, n_docs = dict(counter), max(len(rows), 1)
    avg_len = (sum(length for _, length in docs) / len(docs)) if docs else 1.0

    present = {tok for tf, _ in docs for tok in tf}
    fuzzy: dict[str, list[str]] = {}
    missing = [t for t in qtoks if t not in present]
    if missing:
        pool = set(present)
        if vocab is not None:
            for idx, v in enumerate(vocab):
                if idx >= MAX_FUZZY_VOCAB:
                    break
                pool.add(v)
        fuzzy = fuzzy_expand(missing, pool)

    scored: list[tuple[int, float, tuple, dict[str, Any]]] = []
    # A compound identifier is a single lookup, not a bag of unrelated words.
    # Requiring each component prevents a removed `old_code` from matching
    # `new_code` merely because both share the generic suffix.
    compound_lookup = len(terms) == 1 and len(qtoks) > 1 and not any(c.isspace() for c in terms[0])
    for row, (tf, length) in zip(rows, docs):
        score = 0.0
        matched = 0
        for tok in qtoks:
            weight = 1.0
            freq = tf.get(tok, 0.0)
            if not freq and tok in fuzzy:
                freq = max((tf.get(near, 0.0) for near in fuzzy[tok]), default=0.0)
                weight = FUZZY_PENALTY
            if not freq:
                continue
            matched += 1
            term_df = df.get(tok, max(1, int(n_docs * 0.01)))
            norm = freq * (K1 + 1) / (freq + K1 * (1 - B + B * length / avg_len))
            score += weight * idf(term_df, n_docs) * norm
        if score <= 0 or (compound_lookup and matched < len(qtoks)):
            continue
        name = str(row.get("name") or "")
        qname = str(row.get("qualified_name") or "")
        pinned = int(
            str(row.get("id") or "").lower() in exact_keys or qname.lower() in exact_keys
            or name.lower() in exact_keys
        )
        if prior:
            score *= 1.0 + PRIOR_WEIGHT * min(max(prior.get(str(row.get("id") or ""), 0.0), 0.0), 1.0)
        key = (str(row.get("file") or ""), int(row.get("start_line") or 0), str(row.get("id") or ""))
        scored.append((pinned, score, key, row))
    scored.sort(key=lambda x: (-x[0], -round(x[1], 9), x[2]))
    top = scored[:max(1, limit)] if scored else []
    best = top[0][1] if top else 0.0
    second = top[1][1] if len(top) > 1 else 0.0
    gap = round((best - second) / best, 4) if best else 0.0
    pinned_top = bool(top and top[0][0])
    confidence = "high" if pinned_top or (best and gap >= 0.3) else ("medium" if best and gap >= 0.1 else "low")
    if fuzzy and not pinned_top:
        confidence = "low" if confidence != "high" else "medium"
    return {"rows": [r for _, _, _, r in top], "scores": [round(s, 4) for _, s, _, _ in top],
            "confidence": confidence, "gap": gap, "fuzzy": fuzzy, "total_matches": len(scored)}


def legacy_rank(terms: list[str], rows: list[dict[str, Any]], limit: int = 20) -> list[dict[str, Any]]:
    """The previous LIKE-era 3/1 scorer, kept as the evaluation baseline."""
    scored = []
    for s in rows:
        hay = f"{s.get('qualified_name', '')} {s.get('signature', '')} {s.get('file', '')}".lower()
        score = sum(3 if t in str(s.get("name", "")).lower() else (1 if t in hay else 0) for t in terms)
        if score > 0:
            scored.append((score, s))
    scored.sort(key=lambda x: (-x[0], x[1].get("file", ""), x[1].get("start_line", 0)))
    return [s for _, s in scored[:limit]]


def evaluate(
    ranker: Callable[[list[str]], list[str]], labeled: list[dict[str, Any]], ks: tuple[int, ...] = (1, 3, 5),
) -> dict[str, Any]:
    """recall@k and MRR for ``ranker(terms) -> ordered symbol ids`` over labeled queries.

    Each item: ``{"query": str, "relevant": [ids]}``.  Queries with no relevant ids are skipped.
    """
    n = 0
    hits = {k: 0.0 for k in ks}
    rr = 0.0
    for item in labeled:
        relevant = set(item.get("relevant") or [])
        if not relevant:
            continue
        n += 1
        ids = ranker([t for t in str(item["query"]).lower().split() if t])
        first = next((i for i, sid in enumerate(ids, 1) if sid in relevant), 0)
        rr += 1.0 / first if first else 0.0
        for k in ks:
            hits[k] += len(relevant & set(ids[:k])) / len(relevant)
    if not n:
        return {"queries": 0}
    return {"queries": n, "mrr": round(rr / n, 4), **{f"recall@{k}": round(hits[k] / n, 4) for k in ks}}


# --- optional importance prior --------------------------------------------------

_PRIOR_CACHE: dict[tuple[str, int], dict[str, float]] = {}
MAX_PRIOR_FILES = 3000


def file_prior(conn: Any, cache_key: tuple[str, int] | None = None) -> dict[str, float]:
    """File path -> PageRank-derived importance in [0, 1], bounded to ``MAX_PRIOR_FILES``.

    Edges follow the ``imports`` table (token -> file whose stem or dotted path matches).
    Returns ``{}`` (no prior) when the graph is too large or empty.
    """
    if cache_key and cache_key in _PRIOR_CACHE:
        return _PRIOR_CACHE[cache_key]
    try:
        files = [str(r[0]) for r in conn.execute("SELECT path FROM files")]
        if not files or len(files) > MAX_PRIOR_FILES:
            return {}
        from runtime.repo_map import _pagerank

        by_stem: dict[str, list[str]] = {}
        for f in files:
            stem = f.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            by_stem.setdefault(stem, []).append(f)
            by_stem.setdefault(f.rsplit(".", 1)[0].replace("/", "."), []).append(f)
        edges: dict[str, set[str]] = {}
        for src, tok in conn.execute("SELECT src_file, token FROM imports"):
            for target in by_stem.get(str(tok).split(".")[-1], []) + by_stem.get(str(tok), []):
                if target != src:
                    edges.setdefault(str(src), set()).add(target)
        ranks = _pagerank(sorted(files), edges)
    except Exception:
        return {}
    top = max(ranks.values(), default=0.0)
    out = {f: (r / top if top else 0.0) for f, r in ranks.items()}
    if cache_key:
        _PRIOR_CACHE.clear()
        _PRIOR_CACHE[cache_key] = out
    return out


def split_terms_for_sql(terms: list[str]) -> list[str]:
    """Substrings used to over-fetch SQL candidates: terms plus their identifier parts (len >= 3)."""
    out: list[str] = []
    for tok in list(terms) + query_tokens(terms):
        low = tok.lower()
        if len(low) >= 3 and low not in out:
            out.append(low)
    return out[:24]


# --- semantic retrieval interface (item 268) and drift canary (item 180) ----------

SEMANTIC_ENV = "TERSER_SEMANTIC_RETRIEVAL"
CANARY_TEXTS = ("def parse_config(path): return json.load(open(path))", "class HttpClient: pass",
                "fn main() { println!(\"hello\"); }")


def semantic_enabled(env: dict[str, str] | None = None) -> bool:
    """Off unless explicitly enabled; never implied by an embedder merely being installed."""
    return str((env or os.environ).get(SEMANTIC_ENV, "")).strip().lower() in ("1", "true", "on", "yes")


class Embedder:
    """Interface for an optional embedding provider.  Terser ships no implementation.

    ``identity()`` must return model name, version, dimensions and normalization; it is
    stored with the index so a silent model swap is detectable.
    """

    def identity(self) -> dict[str, Any]:  # pragma: no cover - interface
        raise NotImplementedError

    def embed(self, texts: list[str]) -> list[list[float]]:  # pragma: no cover - interface
        raise NotImplementedError


def embedder_identity(embedder: Embedder) -> dict[str, Any]:
    ident = dict(embedder.identity())
    for key in ("model", "version", "dimensions", "normalized"):
        ident.setdefault(key, None)
    return ident


def canary_record(embedder: Embedder) -> dict[str, Any]:
    """Embed the fixed canary inputs and keep identity + digests (a diagnostic, not proof)."""
    vectors = embedder.embed(list(CANARY_TEXTS))
    rounded = [[round(float(x), 5) for x in vec] for vec in vectors]
    return {"identity": embedder_identity(embedder), "texts": len(CANARY_TEXTS),
            "dimensions": len(rounded[0]) if rounded else 0,
            "digest": hashlib.sha256(json.dumps(rounded).encode()).hexdigest(), "vectors": rounded}


def compare_canary(stored: dict[str, Any] | None, current: dict[str, Any], tolerance: float = 1e-3) -> dict[str, Any]:
    """Classify drift between a stored canary and a fresh one.  Never claims model equivalence."""
    if not stored:
        return {"status": "no_baseline", "action": "record_canary"}
    if stored.get("identity") != current.get("identity"):
        return {"status": "identity_changed", "action": "rebuild_index", "lexical_fallback": True}
    if stored.get("dimensions") != current.get("dimensions"):
        return {"status": "dimension_changed", "action": "rebuild_index", "lexical_fallback": True}
    worst = 0.0
    for a, b in zip(stored.get("vectors") or [], current.get("vectors") or []):
        worst = max(worst, max((abs(x - y) for x, y in zip(a, b)), default=0.0))
    if worst > tolerance:
        return {"status": "suspected_drift", "max_abs_diff": round(worst, 6), "action": "rebuild_index",
                "lexical_fallback": True,
                "note": "Same declared identity but different output; diagnostic only."}
    return {"status": "consistent", "max_abs_diff": round(worst, 6),
            "note": "Canary agreement is a diagnostic, not proof of model equivalence."}


def semantic_rerank(
    query: str, rows: list[dict[str, Any]], embedder: Embedder | None, *, env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Optional rerank hook.  Falls back to the lexical order unless enabled and usable.

    Returns ``{"rows", "mode", "model"}``; ``mode`` is ``lexical`` whenever the hook is off,
    no embedder is supplied, or the embedder raises.
    """
    if not semantic_enabled(env) or embedder is None or not rows:
        return {"rows": rows, "mode": "lexical", "model": None}
    try:
        ident = embedder_identity(embedder)
        vecs = embedder.embed([query] + [f"{r.get('name', '')} {r.get('signature', '')}" for r in rows])
        q, rest = vecs[0], vecs[1:]

        def cos(a: list[float], b: list[float]) -> float:
            na = math.sqrt(sum(x * x for x in a)) or 1.0
            nb = math.sqrt(sum(x * x for x in b)) or 1.0
            return sum(x * y for x, y in zip(a, b)) / (na * nb)

        order = sorted(range(len(rows)), key=lambda i: (-round(cos(q, rest[i]), 9), i))
        return {"rows": [rows[i] for i in order], "mode": "semantic", "model": ident}
    except Exception:
        return {"rows": rows, "mode": "lexical", "model": None}


def semantic_recall_gate(
    embedder: Embedder | None, labeled: list[dict[str, Any]], rows: list[dict[str, Any]], *,
    k: int = 5, env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Labeled gate: semantic reranking is allowed only if recall@k and MRR are not worse than lexical.

    Both modes are scored on the same labeled queries over the same candidate rows; the verdict is
    ``pass`` / ``fail`` / ``skipped`` (disabled or no embedder). A pass is evidence for this fixture
    only, never a general quality claim.
    """
    on = dict(env or os.environ)
    on[SEMANTIC_ENV] = "1"
    if embedder is None or not semantic_enabled(env):
        return {"status": "skipped", "reason": "semantic retrieval is off or no embedder supplied; lexical stays in use"}

    def run(use_semantic: bool, terms: list[str]) -> list[str]:
        lex = rank_rows(terms, rows, limit=max(k, 10))["rows"]
        if not use_semantic:
            return [r["id"] for r in lex]
        out = semantic_rerank(" ".join(terms), lex, embedder, env=on)
        return [r["id"] for r in out["rows"]]

    lexical = evaluate(lambda t: run(False, t), labeled, ks=(k,))
    semantic = evaluate(lambda t: run(True, t), labeled, ks=(k,))
    if not lexical.get("queries"):
        return {"status": "skipped", "reason": "no labeled queries"}
    ok = semantic[f"recall@{k}"] >= lexical[f"recall@{k}"] and semantic["mrr"] >= lexical["mrr"]
    return {"status": "pass" if ok else "fail", "lexical": lexical, "semantic": semantic,
            "action": "allow_semantic_rerank" if ok else "keep_lexical_only"}

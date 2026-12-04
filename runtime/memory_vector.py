"""Optional pluggable vector scorer for hybrid memory recall, with lexical fallback and drift canary.

No model is bundled or downloaded: callers inject a VectorScorer. Everything here is bounded
(top-k <= 50, candidate cap), workspace-scoped (vectors live in the workspace's own database),
and deletion-propagating (rows cascade with their memory)."""
from __future__ import annotations

import hashlib
import json
import math
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

CANARY_TEXTS = ("terser memory canary alpha", "database backup procedure", "生产环境配置")
_IDENTITY_FIELDS = ("model", "version", "dimensions", "normalization")


class VectorScorer(Protocol):
    def identity(self) -> Mapping[str, Any]:
        """{model, version, dimensions, normalization} - recorded with every index."""

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """One vector per text, each of `dimensions` finite floats."""


class HashedNgramScorer:
    """Deterministic character-trigram hashing embedder. A test double / baseline: it captures
    surface similarity only and is NOT a semantic model."""

    def __init__(self, dimensions: int = 64, version: str = "1"):
        self.dimensions, self.version = dimensions, version

    def identity(self) -> dict[str, Any]:
        return {"model": "hashed-ngram", "version": self.version, "dimensions": self.dimensions,
                "normalization": "l2"}

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        out = []
        for text in texts:
            t = f"  {unicodedata.normalize('NFKC', text).casefold()}  "
            vec = [0.0] * self.dimensions
            for i in range(len(t) - 2):
                h = int.from_bytes(hashlib.blake2b(t[i:i + 3].encode(), digest_size=4).digest(), "big")
                vec[h % self.dimensions] += 1.0
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            out.append([v / norm for v in vec])
        return out


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b):
        return 0.0
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(x * x for x in b))
    return sum(x * y for x, y in zip(a, b)) / (na * nb) if na and nb else 0.0


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def _valid(vectors: Any, count: int, dims: int) -> bool:
    return (isinstance(vectors, list) and len(vectors) == count and
            all(isinstance(v, list) and len(v) == dims and all(isinstance(x, (int, float)) and math.isfinite(x) for x in v)
                for v in vectors))


def _meta(db, key: str) -> Any:
    from runtime.memory import has_table
    if not has_table(db, "memory_embedding_meta"):
        return None
    row = db.execute("SELECT value FROM memory_embedding_meta WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def build_index(store, scorer: VectorScorer, *, max_records: int = 2_000, batch: int = 64,
                canary_texts: Sequence[str] = CANARY_TEXTS) -> dict[str, Any]:
    """(Re)build atomically: vectors are computed first, then swapped in a single transaction, so a
    scorer failure or interruption leaves the previous index intact. Records the model identity,
    dimensions, normalization and a canary vector set for later drift checks."""
    from runtime.memory import ACTIVE_SQL, has_column
    try:
        identity = dict(scorer.identity())
        dims = int(identity["dimensions"])
        with store._connect() as db:
            if db is None:
                return {"ok": True, "indexed": 0, "generation": None}
            active = " WHERE " + ACTIVE_SQL if has_column(db, "memories", "superseded_by") else ""
            rows = db.execute("SELECT id, text FROM memories" + active + " ORDER BY updated_at DESC, id LIMIT ?",
                              (max_records,)).fetchall()
        vectors: list[list[float]] = []
        for i in range(0, len(rows), batch):
            part = scorer.embed([r["text"] for r in rows[i:i + batch]])
            if not _valid(part, len(rows[i:i + batch]), dims):
                return {"ok": False, "error": "scorer returned invalid or wrong-dimension vectors"}
            vectors += part
        canary = scorer.embed(list(canary_texts))
        if not _valid(canary, len(canary_texts), dims):
            return {"ok": False, "error": "scorer returned invalid canary vectors"}
    except Exception as error:  # injected scorer: any failure keeps the old index
        return {"ok": False, "error": f"{type(error).__name__}: {error}"}
    with store._connect(write=True) as db:
        generation = (_meta(db, "generation") or 0) + 1
        for row, vector in zip(rows, vectors):
            current = db.execute("SELECT text FROM memories WHERE id=?", (row["id"],)).fetchone()
            if current is None or current["text"] != row["text"]:
                continue  # edited/deleted while embedding
            db.execute("INSERT INTO memory_embeddings VALUES (?, ?, ?, ?, ?)",
                       (row["id"], generation, _text_hash(row["text"]), dims, json.dumps([round(x, 6) for x in vector])))
        db.execute("DELETE FROM memory_embeddings WHERE generation<?", (generation,))
        for key, value in (("generation", generation), ("identity", identity),
                           ("canary", {"texts": list(canary_texts), "vectors": canary})):
            db.execute("INSERT INTO memory_embedding_meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (key, json.dumps(value)))
    return {"ok": True, "indexed": len(rows), "generation": generation}


def check_drift(store, scorer: VectorScorer, *, tolerance: float = 0.995) -> dict[str, Any]:
    """Diagnostic only (not proof of model equivalence): compares identity fields, then re-embeds the
    stored canary texts. status: no_index | ok | incompatible | drifted | error. Only 'ok' is usable;
    otherwise recall falls back to lexical and `build_index` offers a safe rebuild."""
    with store._connect() as db:
        if db is None:
            return {"status": "no_index", "usable": False}
        recorded, canary, generation = _meta(db, "identity"), _meta(db, "canary"), _meta(db, "generation")
    if not recorded or not canary or generation is None:
        return {"status": "no_index", "usable": False}
    try:
        now = dict(scorer.identity())
        changed = [f for f in _IDENTITY_FIELDS if recorded.get(f) != now.get(f)]
        if changed:
            return {"status": "incompatible", "usable": False, "changed_fields": changed,
                    "recorded": recorded, "current": now, "action": "rebuild index (build_index)"}
        vectors = scorer.embed(canary["texts"])
        if not _valid(vectors, len(canary["texts"]), int(now["dimensions"])):
            return {"status": "drifted", "usable": False, "reason": "invalid canary vectors", "action": "rebuild index"}
    except Exception as error:
        return {"status": "error", "usable": False, "error": f"{type(error).__name__}: {error}"}
    worst = min(cosine(a, b) for a, b in zip(vectors, canary["vectors"]))
    if worst < tolerance:
        return {"status": "drifted", "usable": False, "min_canary_cosine": round(worst, 6),
                "action": "rebuild index (build_index)"}
    return {"status": "ok", "usable": True, "min_canary_cosine": round(worst, 6)}


def _lexical_score(hit: tuple[bool, int, int, int], n_terms: int) -> float:
    phrase, content, evidence, approx = hit
    return min(1.0, (2 * content + evidence + approx + (2 if phrase else 0)) / (2 * max(1, n_terms) + 2))


def hybrid_recall(store, query: str, scorer: VectorScorer | None = None, *, limit: int = 8,
                  alpha: float = 0.5, max_candidates: int = 200, verify_drift: bool = True) -> list[dict[str, Any]]:
    """Lexical+vector recall. combined = alpha*cosine + (1-alpha)*lexical over at most
    `max_candidates` indexed records. Falls back deterministically to lexical (labelled with
    `retrieval.fallback_reason`) when no scorer, no usable index, drift, or any scorer error."""
    from runtime.memory import ACTIVE_SQL, MemoryStore, _public, has_column
    limit = max(0, min(50, int(limit)))
    alpha = min(1.0, max(0.0, alpha))
    q, terms, subs = MemoryStore._query_terms(query)

    def lexical(reason: str | None) -> list[dict[str, Any]]:
        out = []
        for record in store.recall(query, limit=limit):
            out.append({**record, "retrieval": {"mode": "lexical", **({"fallback_reason": reason} if reason else {})}})
        return out

    if scorer is None:
        return lexical("no scorer configured")
    if not q or not terms and not subs:
        return lexical("empty query")
    if verify_drift:
        drift = check_drift(store, scorer)
        if not drift["usable"]:
            return lexical(f"vector index {drift['status']}")
    try:
        qvec = scorer.embed([q])[0]
        with store._connect() as db:
            if db is None:
                return []
            gen = _meta(db, "generation")
            if gen is None:
                return lexical("vector index no_index")
            active = " AND " + ACTIVE_SQL.replace("superseded_by", "memories.superseded_by") \
                if has_column(db, "memories", "superseded_by") else ""
            rows = db.execute(
                "SELECT memories.*, memory_embeddings.vector AS _vec, memory_embeddings.text_hash AS _hash "
                "FROM memory_embeddings JOIN memories ON memories.id=memory_embeddings.memory_id "
                "WHERE memory_embeddings.generation=?" + active + " ORDER BY memories.updated_at DESC, memories.id LIMIT ?",
                (gen, max_candidates)).fetchall()
            lex = {row["id"]: _lexical_score(hit, len(terms) + len(subs))
                   for hit, row in store._iter_matches(db, *store._filter_sql(db, None, False), q, terms, subs)}
        scored = []
        for row in rows:
            if row["_hash"] != _text_hash(row["text"]):
                continue  # stale vector (record edited since indexing): never trust it
            cos = max(0.0, cosine(qvec, json.loads(row["_vec"])))
            scored.append((alpha * cos + (1 - alpha) * lex.get(row["id"], 0.0), cos, lex.get(row["id"], 0.0), row))
        seen = {item[3]["id"] for item in scored}
        with store._connect() as db:
            extra = []
            if lex.keys() - seen:
                for rid in sorted(lex.keys() - seen):
                    extra.append(db.execute("SELECT * FROM memories WHERE id=?", (rid,)).fetchone())
        for row in extra:
            if row is not None:
                scored.append(((1 - alpha) * lex[row["id"]], 0.0, lex[row["id"]], row))
        scored.sort(key=lambda s: (-s[0], -s[3]["updated_at"], s[3]["id"]))
        return [{**_public(row), "retrieval": {"mode": "hybrid", "combined": round(score, 4),
                                               "vector": round(cos, 4), "lexical": round(lx, 4)}}
                for score, cos, lx, row in scored[:limit] if score > 0]
    except Exception as error:
        return lexical(f"scorer error: {type(error).__name__}")

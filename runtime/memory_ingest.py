"""Resumable, replay-safe ingestion with durable scoped event identities and checkpoints."""
from __future__ import annotations

import hashlib
import time
from collections.abc import Iterable, Mapping
from typing import Any

MAX_BATCH = 500


def _digest(stream: str, position: str) -> str:
    return hashlib.sha256(f"{stream}\x1f{position}".encode("utf-8")).hexdigest()


def checkpoint(store, stream: str) -> dict[str, Any]:
    """Return {"position", "status"}: ok | missing | corrupt. Corrupt is treated as 'restart';
    replay is safe because event identities dedupe."""
    from runtime.memory import _label, has_table
    stream = _label(stream, "stream")
    with store._connect() as db:
        if db is None or not has_table(db, "memory_checkpoints"):
            return {"position": None, "status": "missing"}
        row = db.execute("SELECT position, check_digest FROM memory_checkpoints WHERE stream=?", (stream,)).fetchone()
    if row is None:
        return {"position": None, "status": "missing"}
    if row["check_digest"] != _digest(stream, row["position"]):
        return {"position": None, "status": "corrupt"}
    return {"position": row["position"], "status": "ok"}


def ingest_batch(store, stream: str, events: list[Mapping[str, Any]], *, position: str | None = None) -> dict[str, Any]:
    """Atomically persist events and (optionally) advance the stream checkpoint in ONE transaction.

    Event keys: event_id (required, unique per stream), text, kind, source, evidence, session_id,
    acquisition_tokens, source_revision. Identity is (stream, event_id): a replay is a no-op,
    separate events with identical text are both kept, and an event whose record was deleted is
    never resurrected (forgotten_events tombstone). Invalid events are reported in `rejected`
    (deterministic, permanent) and do not block the checkpoint."""
    from runtime.memory import _clean, _label
    stream = _label(stream, "stream")
    if len(events) > MAX_BATCH:
        raise ValueError(f"At most {MAX_BATCH} events per batch")
    prepared, rejected = [], []
    for index, event in enumerate(events):
        try:
            event_id = _clean(str(event.get("event_id", "")), 128)
            if not event_id:
                raise ValueError("event_id is required")
            item = store._prepare(
                event.get("text", ""), event.get("kind", "note"), event.get("source", "ingest"),
                event.get("evidence", ""), event.get("session_id", ""),
                event_key=f"{stream}\x1f{event_id}", acquisition_tokens=event.get("acquisition_tokens"),
                source_revision=event.get("source_revision"))
            prepared.append((event_id, item))
        except ValueError as error:
            rejected.append({"index": index, "error": str(error)})
    counts = {"stored": 0, "replayed": 0, "forgotten": 0}
    with store._connect(write=True) as db:
        for event_id, item in prepared:
            if db.execute("SELECT 1 FROM forgotten_events WHERE stream=? AND event_id=?", (stream, event_id)).fetchone():
                counts["forgotten"] += 1
            elif db.execute("SELECT 1 FROM memory_ingest_events WHERE stream=? AND event_id=?", (stream, event_id)).fetchone():
                counts["replayed"] += 1
            else:
                record = store._insert(db, item)
                if record is None:
                    counts["forgotten"] += 1
                    continue
                store._extract_topic_dependency(db, record, item)
                db.execute("INSERT INTO memory_ingest_events VALUES (?, ?, ?)", (stream, event_id, record["id"]))
                counts["stored"] += 1
        if position is not None:
            position = str(position)
            db.execute("INSERT INTO memory_checkpoints VALUES (?, ?, ?, ?) ON CONFLICT(stream) DO UPDATE SET "
                       "position=excluded.position, check_digest=excluded.check_digest, updated_at=excluded.updated_at",
                       (stream, position, _digest(stream, position), time.time_ns()))
    return {**counts, "rejected": rejected, "position": position}


def ingest_stream(store, stream: str, items: Iterable[tuple[int, Mapping[str, Any]]], *, batch_size: int = 100) -> dict[str, Any]:
    """Resume from the committed integer checkpoint; items are (position, event) in ascending order.
    Each batch commits its events together with its last position."""
    state = checkpoint(store, stream)
    start = int(state["position"]) if state["status"] == "ok" and str(state["position"]).lstrip("-").isdigit() else -1
    total = {"stored": 0, "replayed": 0, "forgotten": 0, "rejected": 0, "resumed_from": start, "checkpoint": state["status"]}
    batch: list[Mapping[str, Any]] = []
    last = start
    def flush() -> None:
        nonlocal batch
        if batch:
            result = ingest_batch(store, stream, batch, position=str(last))
            for key in ("stored", "replayed", "forgotten"):
                total[key] += result[key]
            total["rejected"] += len(result["rejected"])
            batch = []
    for position, event in items:
        if position <= start:
            continue
        batch.append(event)
        last = position
        if len(batch) >= max(1, min(batch_size, MAX_BATCH)):
            flush()
    flush()
    return total

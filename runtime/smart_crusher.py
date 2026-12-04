"""Terser — SmartCrusher Statistical JSON & API Array Pruner (Reversible).

Features:
  1. Unwraps both top-level JSON arrays and common API envelopes (`items`, `results`,
     `data`, `entries`, `records`, `files`, `issues`, `nodes`, `events`).
  2. Factors out constant keys shared identically across all items into `_const`.
  3. Strips redundant null/empty values where safe.
  4. For 5..40 items: lossless columnar encoding (`_format: "columnar"`, `_const`, `_seq`, `cols`, `rows`;
     `_seq` columns hold start + row_index * step).
  5. For >40 items: statistical SmartCrusher sampling + SQLite FTS5 archive:
       - First 3 items (schema/order)
       - Last 3 items (recency)
       - 100% of error / failed / warning / critical items (unconditional!)
       - Statistical numeric outliers (> 2.0 std dev from mean, e.g. latency/size spikes)
     Full raw JSON is indexed in `sandbox.db` for instant `terse query <id> "<term>"` retrieval.

Pure Python stdlib, fail-open, zero dependencies.
"""
from __future__ import annotations

import json
import math
import re
from typing import Any

from runtime import context_sandbox

_ENVELOPE_KEYS = ("items", "results", "data", "entries", "records", "files", "issues", "nodes", "events", "hits")
_ERROR_RE = re.compile(r"(?i)\b(?:error|err|fail|failed|failure|exception|critical|fatal|panic|timeout|warn|warning)\b")
_MIN_CHARS = 500
_SAMPLE_THRESHOLD = 40


def _is_error_item(item: dict[str, Any]) -> bool:
    for k, v in item.items():
        lk = str(k).lower()
        if lk in ("error", "err", "exception", "traceback") and v not in (None, False, "", [], {}):
            return True
        if lk in ("status", "state", "level", "severity", "outcome") and isinstance(v, str) and _ERROR_RE.search(v):
            return True
        if lk in ("ok", "success", "passed", "healthy") and v is False:
            return True
    return False


def _outlier_indices(items: list[dict[str, Any]], max_outliers: int = 8) -> set[int]:
    """Identify indices with numeric values > 2.0 standard deviations from the mean."""
    numeric_cols: dict[str, list[tuple[int, float]]] = {}
    for idx, item in enumerate(items):
        for k, v in item.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                # Skip monotonic IDs/indexes
                if str(k).lower() in ("id", "index", "idx", "line", "seq", "offset"):
                    continue
                numeric_cols.setdefault(k, []).append((idx, float(v)))

    scored: list[tuple[float, int]] = []
    for _col, pairs in numeric_cols.items():
        if len(pairs) < 10:
            continue
        vals = [v for _, v in pairs]
        mean = sum(vals) / len(vals)
        var = sum((v - mean) ** 2 for v in vals) / len(vals)
        std = math.sqrt(var)
        if std <= 1e-9:
            continue
        for idx, v in pairs:
            z = abs(v - mean) / std
            if z > 2.0:
                scored.append((z, idx))
    scored.sort(reverse=True)
    out: set[int] = set()
    for _z, idx in scored:
        out.add(idx)
        if len(out) >= max_outliers:
            break
    return out


def _common_str_prefix(values: list[str], min_len: int = 10) -> str:
    if not values or len(values[0]) < min_len:
        return ""
    pfx = values[0]
    for v in values[1:]:
        limit = min(len(pfx), len(v))
        i = 0
        while i < limit and pfx[i] == v[i]:
            i += 1
        pfx = pfx[:i]
        if len(pfx) < min_len:
            return ""
    return pfx


def _flatten_uniform_nested(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Losslessly flatten one level of uniform nested dicts (<=12 keys) into dotted keys."""
    if len(items) < 5:
        return items
    nested_keys: list[str] = []
    for k in items[0].keys():
        if "." in str(k):
            continue
        if all(isinstance(it.get(k), dict) and 1 <= len(it[k]) <= 12 for it in items):
            # Avoid key collisions with existing top-level keys
            sub_keys = {f"{k}.{sk}" for it in items for sk in it[k].keys()}
            if not any(sk in it for it in items for sk in sub_keys):
                nested_keys.append(k)
    if not nested_keys:
        return items
    flat: list[dict[str, Any]] = []
    for it in items:
        row: dict[str, Any] = {}
        for k, v in it.items():
            if k in nested_keys:
                for sk, sv in v.items():
                    row[f"{k}.{sk}"] = sv
            else:
                row[k] = v
        flat.append(row)
    return flat


def _same_json_value(left: Any, right: Any) -> bool:
    """Compare JSON values without equating booleans with numbers at any depth."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same_json_value(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_json_value(a, b) for a, b in zip(left, right))
    return left == right


def _factor_and_columnize(items: list[dict[str, Any]], *, lossy: bool = False) -> dict[str, Any] | None:
    if not items:
        return None
    # Column factoring cannot represent absent keys. Constant empty values
    # are retained in lossless mode rather than being confused with absence.
    if not lossy and any(item.keys() != items[0].keys() for item in items[1:]):
        return None
    items = _flatten_uniform_nested(items)
    if not lossy and any(item.keys() != items[0].keys() for item in items[1:]):
        return None
    keys: list[str] = []
    seen: set[str] = set()
    for item in items:
        for k in item.keys():
            if k not in seen:
                seen.add(k)
                keys.append(k)
    if not keys:
        return None

    # Factor out keys whose value is identical across ALL items (and drop all-None/empty keys)
    # BEFORE checking column width cap so wide API payloads with many constant/null fields still fold.
    consts: dict[str, Any] = {}
    var_keys: list[str] = []
    for k in keys:
        first = items[0].get(k)
        if all(_same_json_value(it.get(k), first) for it in items):
            if not lossy or first not in (None, "", [], {}):
                consts[k] = first
        else:
            var_keys.append(k)

    # Lossless sparse/dominant-default factoring: if >=80% of rows share a single primitive
    # default value (e.g. None, False, ""), store default + sparse {row_idx: val} map.
    defaults: dict[str, Any] = {}
    sparse: dict[str, dict[str, Any]] = {}
    n_items = len(items)
    if n_items >= 10:
        kept_var: list[str] = []
        for k in var_keys:
            counts: dict[tuple[type, Any], int] = {}
            all_prim = True
            for it in items:
                v = it.get(k)
                if v is None or isinstance(v, (bool, int, float, str)):
                    tk = (type(v), v)
                    counts[tk] = counts.get(tk, 0) + 1
                else:
                    all_prim = False
                    break
            if all_prim and counts:
                best_tk, best_cnt = max(counts.items(), key=lambda kv: kv[1])
                if best_cnt >= int(n_items * 0.80) and (n_items - best_cnt) <= max(3, n_items // 5):
                    def_val = best_tk[1]
                    exc = {str(i): it.get(k) for i, it in enumerate(items) if it.get(k) != def_val or type(it.get(k)) is not best_tk[0]}
                    # Only factor if it actually saves bytes vs dense column
                    dense_est = sum(len(json.dumps(it.get(k), separators=(",", ":"), default=str)) + 1 for it in items)
                    sparse_est = len(json.dumps(exc, separators=(",", ":"), default=str)) + len(k) + 16
                    if sparse_est < int(dense_est * 0.75):
                        defaults[k] = def_val
                        sparse[k] = exc
                        continue
            kept_var.append(k)
        var_keys = kept_var

    if len(var_keys) > 30:
        return None

    # Lossless: integer columns that advance by a fixed step become {"start", "step"}
    # (row i holds start + i * step), e.g. sequential ids.
    seqs: dict[str, dict[str, int]] = {}
    if n_items >= 5:
        for k in list(var_keys):
            vals = [it.get(k) for it in items]
            if not all(type(v) is int and k in it for v, it in zip(vals, items)):
                continue
            step = vals[1] - vals[0]
            if step and all(b - a == step for a, b in zip(vals, vals[1:])):
                seqs[k] = {"start": vals[0], "step": step}
                var_keys.remove(k)

    # Lossless: common string prefix factoring (URLs, paths, ARNs, timestamps)
    prefixes: dict[str, str] = {}
    if n_items >= 5:
        for k in var_keys:
            vals = [it.get(k) for it in items]
            if all(isinstance(v, str) for v in vals):
                pfx = _common_str_prefix(vals, min_len=10)
                if pfx and len(pfx) * (n_items - 1) > len(pfx) + len(k) + 14:
                    prefixes[k] = pfx

    # Lossless: low-cardinality enum/dictionary encoding (2..8 distinct strings across >=12 rows)
    dicts: dict[str, list[str]] = {}
    dict_maps: dict[str, dict[str, int]] = {}
    if n_items >= 12:
        for k in var_keys:
            if k in prefixes:
                continue
            vals = [it.get(k) for it in items]
            if not all(isinstance(v, str) and len(v) >= 4 for v in vals):
                continue
            uniq: list[str] = []
            umap: dict[str, int] = {}
            for v in vals:
                if v not in umap:
                    umap[v] = len(uniq)
                    uniq.append(v)
                    if len(uniq) > 8:
                        break
            if 2 <= len(uniq) <= 8:
                raw_col_bytes = sum(len(v) + 3 for v in vals)
                dict_col_bytes = sum(len(u) + 3 for u in uniq) + n_items * 2 + len(k) + 12
                if dict_col_bytes < int(raw_col_bytes * 0.80):
                    dicts[k] = uniq
                    dict_maps[k] = umap

    rows: list[list[Any]] = []
    for it in items:
        row: list[Any] = []
        for k in var_keys:
            v = it.get(k)
            if k in prefixes and isinstance(v, str):
                v = v[len(prefixes[k]):]
            elif k in dict_maps and isinstance(v, str):
                v = dict_maps[k][v]
            row.append(v)
        rows.append(row)

    out: dict[str, Any] = {"_format": "columnar"}
    if consts:
        out["_const"] = consts
    if defaults:
        out["_default"] = defaults
        out["_sparse"] = sparse
    if seqs:
        out["_seq"] = seqs
    if prefixes:
        out["_prefix"] = prefixes
    if dicts:
        out["_dict"] = dicts
    out["cols"] = var_keys
    out["rows"] = rows
    return out


def _find_all_nested_arrays(
    obj: dict[str, Any],
    max_depth: int = 5,
    max_arrays: int = 4,
) -> list[tuple[list[str], list[dict[str, Any]]]]:
    """Locate up to `max_arrays` uniform arrays of >=5 dicts inside an API/GraphQL envelope."""
    found: list[tuple[list[str], list[dict[str, Any]]]] = []
    seen_keys: set[str] = set()

    # Prefer well-known envelope keys first at this level
    for ek in _ENVELOPE_KEYS:
        val = obj.get(ek)
        if isinstance(val, list) and len(val) >= 5 and all(isinstance(x, dict) for x in val):
            found.append(([ek], val))
            seen_keys.add(ek)
            if len(found) >= max_arrays:
                return found

    for k, v in obj.items():
        if k in seen_keys:
            continue
        if isinstance(v, list) and len(v) >= 5 and all(isinstance(x, dict) for x in v):
            found.append(([k], v))
            if len(found) >= max_arrays:
                return found
        elif max_depth > 1 and isinstance(v, dict):
            sub = _find_all_nested_arrays(v, max_depth=max_depth - 1, max_arrays=max_arrays - len(found))
            for path, arr in sub:
                found.append(([k, *path], arr))
                if len(found) >= max_arrays:
                    return found
    return found


def _find_nested_array(obj: dict[str, Any], max_depth: int = 5) -> tuple[list[str], list[dict[str, Any]]] | None:
    """Locate the first uniform array of >=5 dicts up to `max_depth` levels inside an API/GraphQL envelope."""
    hits = _find_all_nested_arrays(obj, max_depth=max_depth, max_arrays=1)
    return hits[0] if hits else None


_LOSSLESS_MEDIUM_MAX_ITEMS = 80
_LOSSLESS_MEDIUM_MAX_CHARS = 6144


def _crush_item_list(
    items: list[dict[str, Any]],
    *,
    is_ndjson: bool,
    raw_for_archive: str,
    command: str,
    allow_sample: bool = True,
    env: dict[str, str] | None,
) -> dict[str, Any] | None:
    total = len(items)
    if total <= _SAMPLE_THRESHOLD or not allow_sample:
        crushed = _factor_and_columnize(items)
        if crushed is None:
            return None
        if is_ndjson:
            crushed["_source"] = "ndjson"
        return crushed

    # Lossless medium-array path: if 41..80 short items fit compactly in columnar form,
    # keep 100% of items losslessly instead of sampling (zero follow-up query turns).
    if total <= _LOSSLESS_MEDIUM_MAX_ITEMS:
        lossless = _factor_and_columnize(items)
        if lossless is not None:
            if is_ndjson:
                lossless["_source"] = "ndjson"
            if len(json.dumps(lossless, separators=(",", ":"), default=str)) <= _LOSSLESS_MEDIUM_MAX_CHARS:
                return lossless

    # SmartCrusher statistical pruning + CCR FTS5 archive
    keep: set[int] = set(range(min(3, total))) | set(range(max(0, total - 3), total))
    error_count = 0
    for idx, it in enumerate(items):
        if _is_error_item(it):
            keep.add(idx)
            error_count += 1
    keep |= _outlier_indices(items)

    kept_indices = sorted(keep)
    sampled = [items[i] for i in kept_indices]
    crushed = _factor_and_columnize(sampled, lossy=True)
    if crushed is None:
        return None
    aid = context_sandbox.store_output(raw_for_archive, command=command or "json_payload", env=env)
    if not aid:
        return None
    if is_ndjson:
        crushed["_source"] = "ndjson"
    crushed["_total_items"] = total
    crushed["_kept_items"] = len(sampled)
    crushed["_kept_indices"] = kept_indices
    if error_count:
        crushed["_errors_preserved"] = error_count
    crushed["_retrieve"] = context_sandbox.retrieval_hint(aid, "query", env=env).strip("`")
    return crushed


def _replace_nested(obj: Any, path: list[str], replacement: Any) -> Any:
    if not path:
        return replacement
    if isinstance(obj, dict):
        # Preserve all sibling keys (including empty lists/dicts/nulls like `"errors": []`)
        # so semantic meaning is never altered during lossless/columnar crushing.
        out = dict(obj)
        out[path[0]] = _replace_nested(obj[path[0]], path[1:], replacement)
        return out
    return obj


def _try_parse_ndjson(stripped: str) -> list[dict[str, Any]] | None:
    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    if len(lines) < 5:
        return None
    if not all(ln.startswith("{") and ln.endswith("}") for ln in lines[:10]):
        return None
    items: list[dict[str, Any]] = []
    for ln in lines:
        try:
            obj = json.loads(ln)
        except (ValueError, json.JSONDecodeError):
            return None
        if not isinstance(obj, dict):
            return None
        items.append(obj)
    return items


def crush_json(
    text: str,
    *,
    command: str = "",
    allow_sample: bool = True,
    env: dict[str, str] | None = None,
) -> str | None:
    """Apply SmartCrusher columnar/statistical compression to large JSON, nested GraphQL, or NDJSON payloads.

    When `allow_sample=False`, only 100% lossless transforms (columnar factoring and JSON minification)
    are applied—never statistical sampling. Returns compressed JSON string if savings >= 20%, else None.
    """
    stripped = (text or "").strip()
    if len(stripped) < _MIN_CHARS or stripped[:1] not in ("[", "{"):
        return None

    data: Any = None
    is_ndjson = False
    try:
        data = json.loads(stripped)
    except (ValueError, json.JSONDecodeError):
        nd_items = _try_parse_ndjson(stripped)
        if nd_items is None:
            return None
        data = nd_items
        is_ndjson = True

    targets: list[tuple[list[str], list[dict[str, Any]]]] = []
    if isinstance(data, list) and len(data) >= 5 and all(isinstance(x, dict) for x in data):
        targets = [([], data)]
    elif isinstance(data, dict):
        targets = _find_all_nested_arrays(data, max_depth=5, max_arrays=4)

    if not targets:
        # Lossless minification fallback for pretty-printed single JSON objects/arrays
        if not is_ndjson and len(stripped) >= _MIN_CHARS:
            minified = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
            if len(minified) < int(len(stripped) * 0.95) and (len(stripped) - len(minified)) >= 40:
                return minified
        return None

    result_obj: Any = data
    any_crushed = False
    for path, items in targets:
        crushed = _crush_item_list(
            items,
            is_ndjson=is_ndjson,
            raw_for_archive=stripped,
            command=command,
            allow_sample=allow_sample,
            env=env,
        )
        if crushed is None:
            continue
        any_crushed = True
        result_obj = _replace_nested(result_obj, path, crushed) if path else crushed

    if not any_crushed:
        return None

    encoded = json.dumps(result_obj, separators=(",", ":"), default=str)
    if len(encoded) < int(len(stripped) * 0.80):
        return encoded
    return None


def crush_mixed_ndjson(
    text: str,
    *,
    command: str = "",
    env: dict[str, str] | None = None,
) -> str | None:
    """Fold contiguous runs of >=5 JSON-object lines inside mixed stdout (e.g. server logs with banners)."""
    if not text or len(text) < _MIN_CHARS or "{" not in text:
        return None
    lines = text.splitlines()
    if len(lines) < 5:
        return None

    out: list[str] = []
    i, n = 0, len(lines)
    changed = False
    while i < n:
        s = lines[i].strip()
        if s.startswith("{") and s.endswith("}"):
            j = i
            items: list[dict[str, Any]] = []
            while j < n:
                cur_s = lines[j].strip()
                if not (cur_s.startswith("{") and cur_s.endswith("}")):
                    break
                try:
                    obj = json.loads(cur_s)
                except (ValueError, json.JSONDecodeError):
                    break
                if not isinstance(obj, dict):
                    break
                items.append(obj)
                j += 1
            if len(items) >= 5:
                raw_block = "\n".join(lines[i:j])
                crushed = crush_json(raw_block, command=command, env=env)
                if crushed is not None and len(crushed) < int(len(raw_block) * 0.85):
                    out.append(crushed)
                    changed = True
                    i = j
                    continue
            out.extend(lines[i : max(j, i + 1)])
            i = max(j, i + 1)
        else:
            out.append(lines[i])
            i += 1

    if not changed:
        return None
    rendered = "\n".join(out)
    return rendered if len(rendered) < int(len(text) * 0.85) else None


def shape_digest_json(items: list[dict[str, Any]], max_bytes: int = 256) -> str | None:
    """Zero-LLM statistical digest for >=20 JSON objects: skewed keys + numeric extremes."""
    if not isinstance(items, list) or len(items) < 20:
        return None
    objs = [x for x in items if isinstance(x, dict)]
    if len(objs) < 20:
        return None
    n = len(objs)
    keys = list(dict.fromkeys(k for o in objs[:50] for k in o.keys()))[:24]
    notes: list[str] = []
    for k in keys:
        vals = [o.get(k) for o in objs]
        nums = [float(v) for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if len(nums) >= max(5, n // 2):
            lo, hi = min(nums), max(nums)
            if lo != hi:
                notes.append(f"{k}=[{lo:g}..{hi:g}]")
            continue
        counts: dict[str, int] = {}
        for v in vals:
            s = json.dumps(v, sort_keys=True, default=str) if isinstance(v, (dict, list)) else str(v)
            counts[s] = counts.get(s, 0) + 1
        if len(counts) >= 2:
            top_val, top_n = max(counts.items(), key=lambda kv: kv[1])
            if top_n / n >= 0.90:
                rare = [f"{rv}({rn})" for rv, rn in sorted(counts.items(), key=lambda kv: kv[1])[:2] if rv != top_val]
                if rare:
                    notes.append(f"{k}:{top_val[:20]}({top_n}/{n});rare={','.join(rare)[:40]}")
    if not notes:
        return None
    out = f"[Shape n={n}] " + "; ".join(notes)
    encoded = out.encode("utf-8", errors="replace")
    if len(encoded) > max_bytes:
        out = encoded[: max(32, max_bytes - 3)].decode("utf-8", errors="ignore") + "..."
    return out


_DRAIN_NUM_RE = re.compile(r"(?:\b0x[0-9a-fA-F]+\b|\b\d+(?:\.\d+)*\b)")


def drain_log_digest(lines: list[str], *, max_bytes: int = 256, max_clusters: int = 64) -> str | None:
    """Drain-style log template miner surfacing rare/anomalous templates in <=256 B."""
    if not lines or len(lines) < 12:
        return None
    clusters: list[dict[str, Any]] = []
    for raw in lines[:4000]:
        s = raw.strip()
        if not s:
            continue
        toks = [_DRAIN_NUM_RE.sub("<*>", t) for t in s.split()[:16]]
        if not toks:
            continue
        best_idx = -1
        best_sim = 0.0
        for idx, cl in enumerate(clusters):
            tmpl = cl["tokens"]
            if len(tmpl) != len(toks):
                continue
            matches = sum(1 for a, b in zip(tmpl, toks) if a == b)
            sim = matches / len(tmpl)
            if sim >= 0.5 and sim > best_sim:
                best_sim = sim
                best_idx = idx
        if best_idx >= 0:
            cl = clusters[best_idx]
            cl["count"] += 1
            cl["tokens"] = [a if a == b else "<*>" for a, b in zip(cl["tokens"], toks)]
        elif len(clusters) < max_clusters:
            clusters.append({"tokens": toks, "count": 1, "sample": s[:90]})
    if len(clusters) < 2:
        return None
    clusters.sort(key=lambda c: (c["count"], len(c["sample"])))
    rare = [f"({c['count']}x) {c['sample']}" for c in clusters[:3] if c["count"] <= max(2, len(lines) // 20)]
    if not rare:
        return None
    encoded = "[Drain rare] " + " | ".join(rare)
    b = encoded.encode("utf-8", errors="replace")
    if len(b) > max_bytes:
        encoded = b[: max(32, max_bytes - 3)].decode("utf-8", errors="ignore") + "..."
    return encoded


_TOON_SIMPLE_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _toon_scalar(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        if v and "," not in v and "\n" not in v and not v[0].isspace() and not v[-1].isspace() and v not in ("null", "true", "false"):
            return v
        return json.dumps(v, ensure_ascii=False)
    return json.dumps(v, separators=(",", ":"), ensure_ascii=False, default=str)


def encode_toon(obj: Any) -> str | None:
    """Lossless TOON: tabular serializer for homogeneous object arrays (>=50% cell fill)."""
    if isinstance(obj, list):
        items = [x for x in obj if isinstance(x, dict)]
        if len(items) < 3 or len(items) != len(obj):
            return None
        cols: list[str] = []
        seen: set[str] = set()
        for it in items:
            for k in it.keys():
                ks = str(k)
                if ks not in seen:
                    seen.add(ks)
                    cols.append(ks)
        if not cols or len(cols) > 30:
            return None
        non_empty = sum(1 for it in items for c in cols if it.get(c) is not None and it.get(c) != "")
        if non_empty * 2 < len(items) * len(cols):
            return None
        hdr = "#" + ",".join(c if _TOON_SIMPLE_KEY_RE.match(c) else json.dumps(c) for c in cols)
        rows = [",".join(_toon_scalar(it.get(c)) for c in cols) for it in items]
        toon = "TOON:\n[" + hdr + "\n" + "\n".join(rows) + "]"
        raw = json.dumps(obj, separators=(",", ":"), ensure_ascii=False, default=str)
        return toon if len(toon) < len(raw) else None
    return None

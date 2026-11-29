"""Compact wire formats (#MUNCH/1 and GCX1 TSV) for Terser MCP responses."""
from __future__ import annotations

import csv
import io
import json
from typing import Any


def _find_list_key(payload: dict[str, Any]) -> str | None:
    for key, val in payload.items():
        if isinstance(val, list) and len(val) >= 2 and all(isinstance(x, dict) for x in val):
            return key
    return None


def _intern_prefixes(rows: list[dict[str, Any]], cols: list[str]) -> tuple[dict[str, str], dict[str, str]]:
    """Build @N (path dir) and $N (symbol FQN) legends where uses >= 2 and net savings >= 4 chars."""
    path_counts: dict[str, int] = {}
    fqn_counts: dict[str, int] = {}
    for row in rows:
        for col in cols:
            val = row.get(col)
            if not isinstance(val, str):
                continue
            if "/" in val or "\\" in val:
                norm = val.replace("\\", "/")
                idx = norm.rfind("/")
                if idx > 2:
                    pfx = norm[: idx + 1]
                    path_counts[pfx] = path_counts.get(pfx, 0) + 1
            elif ("::" in val or "." in val) and " " not in val:
                sep = "::" if "::" in val else "."
                idx = val.rfind(sep)
                if idx > 2:
                    pfx = val[: idx + len(sep)]
                    fqn_counts[pfx] = fqn_counts.get(pfx, 0) + 1

    path_legend: dict[str, str] = {}
    for i, (pfx, cnt) in enumerate(sorted(path_counts.items(), key=lambda kv: (-kv[1] * len(kv[0]), kv[0]))):
        tag = f"@{i}"
        net = cnt * (len(pfx) - len(tag)) - (len(tag) + 1 + len(pfx) + 1)
        if cnt >= 2 and net >= 4:
            path_legend[pfx] = tag

    fqn_legend: dict[str, str] = {}
    for i, (pfx, cnt) in enumerate(sorted(fqn_counts.items(), key=lambda kv: (-kv[1] * len(kv[0]), kv[0]))):
        tag = f"${i}"
        net = cnt * (len(pfx) - len(tag)) - (len(tag) + 1 + len(pfx) + 1)
        if cnt >= 2 and net >= 4:
            fqn_legend[pfx] = tag

    return path_legend, fqn_legend


def _escape_cell(val: Any, path_legend: dict[str, str], fqn_legend: dict[str, str]) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, (dict, list)):
        return json.dumps(val, separators=(",", ":"), ensure_ascii=False)
    s = str(val)
    if s.startswith("@"):
        s = "@" + s
    elif s.startswith("$"):
        s = "$" + s
    norm = s.replace("\\", "/")
    for pfx, tag in path_legend.items():
        if norm.startswith(pfx):
            return tag + norm[len(pfx):]
    for pfx, tag in fqn_legend.items():
        if s.startswith(pfx):
            return tag + s[len(pfx):]
    return s


def encode_munch(payload: Any, *, min_savings_ratio: float = 0.15, force: bool = False) -> str:
    """Encode a dict/list payload into #MUNCH/1 (header, legends, scalars, RFC-4180 CSV rows)."""
    raw_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, default=str)
    if isinstance(payload, list):
        rows = [r for r in payload if isinstance(r, dict)]
        scalars: dict[str, Any] = {}
        list_key = "rows"
    elif isinstance(payload, dict):
        list_key = _find_list_key(payload) or ""
        rows = payload[list_key] if list_key else []
        scalars = {k: v for k, v in payload.items() if k != list_key}
    else:
        return raw_json

    if not rows:
        return raw_json

    cols: list[str] = []
    seen_cols: set[str] = set()
    for r in rows:
        for k in r.keys():
            if k not in seen_cols:
                seen_cols.add(k)
                cols.append(str(k))
    if not cols:
        return raw_json

    path_legend, fqn_legend = _intern_prefixes(rows, cols)
    lines: list[str] = ["#MUNCH/1"]
    for pfx, tag in sorted(path_legend.items(), key=lambda kv: kv[1]):
        lines.append(f"{tag}={pfx}")
    for pfx, tag in sorted(fqn_legend.items(), key=lambda kv: kv[1]):
        lines.append(f"{tag}={pfx}")

    scalar_parts: list[str] = []
    if list_key:
        scalar_parts.append(f"_list={list_key}")
    for k, v in scalars.items():
        if isinstance(v, (str, int, float, bool)) or v is None:
            scalar_parts.append(f"{k}={json.dumps(v, ensure_ascii=False)}")
        else:
            scalar_parts.append(f"{k}={json.dumps(v, separators=(',', ':'), ensure_ascii=False, default=str)}")
    if scalar_parts:
        lines.append(" ".join(scalar_parts))

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(cols)
    for r in rows:
        writer.writerow([_escape_cell(r.get(c), path_legend, fqn_legend) for c in cols])
    lines.append(buf.getvalue().rstrip("\n"))

    encoded = "\n".join(lines)
    if not force:
        savings = (len(raw_json) - len(encoded)) / max(1, len(raw_json))
        if savings < min_savings_ratio:
            return raw_json
    return encoded


def decode_munch(text: str) -> Any:
    """Decode a #MUNCH/1 payload back into Python dict/list structures."""
    stripped = (text or "").strip()
    if not stripped.startswith("#MUNCH/1"):
        return json.loads(stripped)
    lines = stripped.splitlines()
    legends: dict[str, str] = {}
    scalars: dict[str, Any] = {}
    csv_start = len(lines)

    idx = 1
    while idx < len(lines):
        ln = lines[idx]
        if ln.startswith(("@", "$")) and "=" in ln and "," not in ln.split("=", 1)[0]:
            tag, val = ln.split("=", 1)
            legends[tag] = val
            idx += 1
            continue
        if ln.startswith("_list=") or ("=" in ln and "," not in ln.split("=", 1)[0] and " " in ln):
            # Parse whitespace-separated k=v scalar line (JSON values)
            parts = ln.split(" ")
            parsed_ok = True
            for part in parts:
                if "=" not in part:
                    parsed_ok = False
                    break
                k, raw_v = part.split("=", 1)
                if k == "_list":
                    scalars[k] = raw_v
                else:
                    try:
                        scalars[k] = json.loads(raw_v)
                    except ValueError:
                        scalars[k] = raw_v
            if parsed_ok:
                idx += 1
                continue
        csv_start = idx
        break

    csv_text = "\n".join(lines[csv_start:])
    rows: list[dict[str, Any]] = []
    if csv_text.strip():
        reader = csv.reader(io.StringIO(csv_text))
        all_rows = list(reader)
        if all_rows:
            cols = all_rows[0]
            for r in all_rows[1:]:
                obj: dict[str, Any] = {}
                for c, cell in zip(cols, r):
                    val: Any = cell
                    if cell.startswith("@@"):
                        val = cell[1:]
                    elif cell.startswith("$$"):
                        val = cell[1:]
                    elif cell.startswith(("@", "$")):
                        for tag, pfx in legends.items():
                            if cell.startswith(tag):
                                val = pfx + cell[len(tag):]
                                break
                    elif cell == "true":
                        val = True
                    elif cell == "false":
                        val = False
                    elif cell.isdigit():
                        val = int(cell)
                    obj[c] = val
                rows.append(obj)

    list_key = scalars.pop("_list", None)
    if list_key:
        out = dict(scalars)
        out[list_key] = rows
        return out
    return rows


def _gcx1_escape(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, (dict, list)):
        s = json.dumps(val, separators=(",", ":"), ensure_ascii=False, default=str)
    else:
        s = str(val)
    return s.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")


def _gcx1_unescape(cell: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(cell):
        if cell[i] == "\\" and i + 1 < len(cell):
            nxt = cell[i + 1]
            if nxt == "t":
                out.append("\t")
            elif nxt == "n":
                out.append("\n")
            elif nxt == "r":
                out.append("\r")
            elif nxt == "\\":
                out.append("\\")
            else:
                out.append(nxt)
            i += 2
        else:
            out.append(cell[i])
            i += 1
    return "".join(out)


def encode_gcx1(tool_name: str, rows: list[dict[str, Any]], meta: dict[str, Any] | None = None) -> str:
    """Encode tabular rows in GCX1 TSV wire format."""
    cols: list[str] = []
    seen: set[str] = set()
    for r in rows:
        for k in r.keys():
            if k not in seen:
                seen.add(k)
                cols.append(str(k))
    meta_parts = [f"{k}={_gcx1_escape(v)}" for k, v in (meta or {}).items() if v is not None]
    header = f"GCX1 tool={tool_name or 'result'} fields={','.join(cols)}"
    if meta_parts:
        header += " " + " ".join(meta_parts)
    lines = [header]
    for r in rows:
        lines.append("\t".join(_gcx1_escape(r.get(c)) for c in cols))
    return "\n".join(lines)


def decode_gcx1(text: str) -> dict[str, Any]:
    lines = (text or "").splitlines()
    if not lines or not lines[0].startswith("GCX1 "):
        raise ValueError("Not a GCX1 payload")
    tokens = lines[0][5:].split()
    tool = ""
    fields: list[str] = []
    meta: dict[str, str] = {}
    for tok in tokens:
        if "=" not in tok:
            continue
        k, v = tok.split("=", 1)
        if k == "tool":
            tool = v
        elif k == "fields":
            fields = [f for f in v.split(",") if f]
        else:
            meta[k] = _gcx1_unescape(v)
    rows: list[dict[str, str]] = []
    for ln in lines[1:]:
        if not ln:
            continue
        cells = [_gcx1_unescape(c) for c in ln.split("\t")]
        rows.append({f: cells[i] if i < len(cells) else "" for i, f in enumerate(fields)})
    return {"tool": tool, "meta": meta, "rows": rows}


def encode_wire(action: str, payload: Any, *, fmt: str = "auto") -> str:
    """Serialize payload according to `fmt` ('json' | 'munch' | 'gcx1' | 'auto')."""
    mode = (fmt or "auto").strip().lower()
    raw_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, default=str)
    if mode == "json":
        return raw_json
    if mode == "munch":
        return encode_munch(payload, min_savings_ratio=0.0, force=True)
    if mode == "gcx1":
        if isinstance(payload, list):
            rows = [r for r in payload if isinstance(r, dict)]
            return encode_gcx1(action, rows) if rows else raw_json
        if isinstance(payload, dict):
            lk = _find_list_key(payload)
            if lk:
                meta = {k: v for k, v in payload.items() if k != lk and isinstance(v, (str, int, float, bool))}
                return encode_gcx1(action, payload[lk], meta=meta)
        return raw_json
    # "auto": pick #MUNCH/1 only when it beats compact JSON by >= 15%
    return encode_munch(payload, min_savings_ratio=0.15, force=False)

"""Bounded, declarative local transforms for plain JSON tool results.

No expressions or code are evaluated. Invalid operations fail as a unit (the
caller then returns the original response unchanged). Pipeline order:
filter -> sort -> count | aggregate -> offset/limit -> fields.

Spec keys: ``filter`` (legacy ``{field, equals}`` or ``{field, op, value}``
with op in eq/ne/in/gt/gte/lt/lte/contains/startswith/exists), ``sort``
(``{field, descending?}``, deterministic, one comparable type), ``aggregate``
(``{op: sum|min|max|avg|distinct|count_by, field}``), ``count``, ``offset``,
``limit``, ``fields``.
"""
from __future__ import annotations

from typing import Any
import math

MAX_ROWS = 10000
MAX_GROUPS = 1000
_OPS = frozenset({"eq", "ne", "in", "gt", "gte", "lt", "lte", "contains", "startswith", "exists"})
_AGG = frozenset({"sum", "min", "max", "avg", "distinct", "count_by"})
_KEYS = {"filter", "fields", "offset", "limit", "count", "sort", "aggregate"}
_SCALAR = (str, int, float, bool, type(None))


def _scalar_ok(value: Any) -> bool:
    if not isinstance(value, _SCALAR):
        return False
    if isinstance(value, str) and len(value) > 1024:
        return False
    return not (isinstance(value, float) and not math.isfinite(value))


def _field_ok(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 128


def _valid_filter(filt: Any) -> bool:
    if not isinstance(filt, dict) or not _field_ok(filt.get("field")):
        return False
    keys = set(filt)
    if keys == {"field", "equals"}:
        return _scalar_ok(filt["equals"])
    if not keys <= {"field", "op", "value"} or not isinstance(filt.get("op"), str) or filt["op"] not in _OPS:
        return False
    op = filt["op"]
    if op == "exists":
        return "value" not in filt or isinstance(filt["value"], bool)
    if "value" not in filt:
        return False
    value = filt["value"]
    if op == "in":
        return isinstance(value, list) and 1 <= len(value) <= 100 and all(_scalar_ok(v) for v in value)
    if op in ("contains", "startswith"):
        return isinstance(value, str) and 0 < len(value) <= 1024
    if op in ("gt", "gte", "lt", "lte"):
        return _scalar_ok(value) and isinstance(value, (str, int, float)) and not isinstance(value, bool)
    return _scalar_ok(value)


def valid(spec: Any) -> bool:
    if not isinstance(spec, dict) or set(spec) - _KEYS:
        return False
    if "filter" in spec and not _valid_filter(spec["filter"]):
        return False
    sort = spec.get("sort")
    if sort is not None and (not isinstance(sort, dict) or set(sort) - {"field", "descending"}
                             or not _field_ok(sort.get("field"))
                             or ("descending" in sort and type(sort["descending"]) is not bool)):
        return False
    agg = spec.get("aggregate")
    if agg is not None:
        if (not isinstance(agg, dict) or set(agg) != {"op", "field"} or not isinstance(agg["op"], str) or agg["op"] not in _AGG
                or not _field_ok(agg["field"]) or "count" in spec or "fields" in spec):
            return False
    fields = spec.get("fields")
    if fields is not None and (not isinstance(fields, list) or not 1 <= len(fields) <= 32
                               or any(not _field_ok(x) for x in fields)
                               or len(set(fields)) != len(fields)):
        return False
    for key in ("offset", "limit"):
        if key in spec and (type(spec[key]) is not int or not 0 <= spec[key] <= MAX_ROWS):
            return False
    return "count" not in spec or type(spec["count"]) is bool


def _num(value: Any) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _match(row: dict[str, Any], filt: dict[str, Any]) -> bool:
    field = filt["field"]
    if "equals" in filt:
        return field in row and type(row[field]) is type(filt["equals"]) and row[field] == filt["equals"]
    op, value = filt["op"], filt.get("value")
    if op == "exists":
        return (field in row and row[field] is not None) == (value if isinstance(value, bool) else True)
    if field not in row:
        return op == "ne"
    cell = row[field]
    if op == "eq":
        return type(cell) is type(value) and cell == value
    if op == "ne":
        return not (type(cell) is type(value) and cell == value)
    if op == "in":
        return any(type(cell) is type(v) and cell == v for v in value)
    if op == "contains":
        return isinstance(cell, str) and value in cell
    if op == "startswith":
        return isinstance(cell, str) and cell.startswith(value)
    # Ordering comparisons require both sides to be numbers or both strings.
    if _num(cell) and _num(value) or isinstance(cell, str) and isinstance(value, str):
        return {"gt": cell > value, "gte": cell >= value, "lt": cell < value, "lte": cell <= value}[op]
    return False


def _sort(rows: list[dict[str, Any]], spec: dict[str, Any]) -> list[dict[str, Any]]:
    field = spec["field"]
    present = [r for r in rows if field in r]
    missing = [r for r in rows if field not in r]
    values = [r[field] for r in present]
    if values and not (all(_num(v) for v in values) or all(isinstance(v, str) for v in values)):
        raise ValueError("sort field must hold only numbers or only strings")
    ordered = sorted(present, key=lambda r: r[field], reverse=bool(spec.get("descending")))  # stable
    return ordered + missing


def _aggregate(rows: list[dict[str, Any]], spec: dict[str, Any]) -> dict[str, Any]:
    op, field = spec["op"], spec["field"]
    values = [r[field] for r in rows if field in r]
    if op in ("sum", "min", "max", "avg"):
        if any(not _num(v) for v in values):
            raise ValueError("aggregate requires numeric values")
        if not values:
            return {"aggregate": {"op": op, "field": field, "value": 0 if op == "sum" else None, "rows": 0}}
        try:
            if op == "sum":
                result: Any = sum(values) if all(type(v) is int for v in values) else math.fsum(values)
            elif op == "avg":
                result = math.fsum(values) / len(values)
            else:
                result = min(values) if op == "min" else max(values)
        except OverflowError as exc:
            raise ValueError("aggregate exceeds numeric range") from exc
        if type(result) is float and not math.isfinite(result):
            raise ValueError("aggregate exceeds numeric range")
        return {"aggregate": {"op": op, "field": field, "value": result, "rows": len(values)}}
    if any(not isinstance(v, (str, int, float, bool, type(None))) or
           (isinstance(v, float) and not math.isfinite(v)) for v in values):
        raise ValueError("aggregate requires scalar values")
    groups: dict[tuple[str, Any], int] = {}
    for v in values:
        key = (type(v).__name__, v)
        groups[key] = groups.get(key, 0) + 1
        if len(groups) > MAX_GROUPS:
            raise ValueError("too many distinct values")
    items = sorted(groups.items(), key=lambda kv: (kv[0][0], str(kv[0][1])))
    if op == "distinct":
        return {"aggregate": {"op": op, "field": field, "values": [k[1] for k, _ in items], "rows": len(values)}}
    return {"aggregate": {"op": op, "field": field, "groups": [{"value": k[1], "count": c} for k, c in items], "rows": len(values)}}


def apply(value: Any, spec: dict[str, Any]) -> Any:
    if not valid(spec) or not isinstance(value, list) or len(value) > MAX_ROWS:
        raise ValueError("transform requires a bounded JSON array and valid options")
    if any(not isinstance(row, dict) for row in value):
        raise ValueError("transform requires an array of objects")
    filt = spec.get("filter")
    if filt is not None:
        value = [row for row in value if _match(row, filt)]
    if spec.get("sort") is not None:
        value = _sort(value, spec["sort"])
    if spec.get("count"):
        return {"count": len(value)}
    if spec.get("aggregate") is not None:
        return _aggregate(value, spec["aggregate"])
    start = spec.get("offset", 0)
    value = value[start:start + spec.get("limit", MAX_ROWS)]
    fields = spec.get("fields")
    if fields is not None:
        value = [{field: row[field] for field in fields if field in row} for row in value]
    return value

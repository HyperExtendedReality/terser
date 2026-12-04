#!/usr/bin/env python3
"""Offline synthetic checks for compression, diagnostic retention and archive safety.

Run ``python scripts/benchmark_integrity.py --json``. This is a small regression
suite, not a measure of agent task success or a comprehensive security audit.
It writes only to a temporary Terser home and never contacts a provider.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime import config, context_sandbox, output_compressor


def run_integrity_benchmark() -> dict:
    """Return per-case outcomes; one failure does not hide the remaining cases."""
    rows = []
    with tempfile.TemporaryDirectory(prefix="terser-integrity-") as temp:
        env = {"TERSER_HOME": str(Path(temp) / "state")}

        def case(name, check):
            start = perf_counter()
            try:
                details = check()
                ok = bool(details.pop("passed"))
                rows.append({"name": name, "passed": ok, **details,
                             "elapsed_ms": round((perf_counter() - start) * 1000, 2)})
            except Exception as exc:
                rows.append({"name": name, "passed": False,
                             "error": f"{type(exc).__name__}: {exc}",
                             "elapsed_ms": round((perf_counter() - start) * 1000, 2)})

        def diagnostic():
            raw = "".join(f"   Compiling crate_{i} v1.0.0\n" for i in range(70))
            raw += "error[E0308]: mismatched types\n  --> src/engine.rs:88:12\n"
            served, _ = output_compressor.compress_output(raw, command="cargo build", returncode=1, env=env)
            return {"passed": all(s in served for s in ("error[E0308]", "src/engine.rs:88:12")),
                    "input_tokens_estimated": config.estimate_tokens(raw),
                    "output_tokens_estimated": config.estimate_tokens(served)}

        def archive_exact():
            raw = "first line\n\nUnicode: café — λ\nlast line\n"
            aid = context_sandbox.store_output(raw, command="test", require_exact=True, env=env)
            full = context_sandbox.expand_output(aid, env=env) if aid else None
            sliced = context_sandbox.expand_output(aid, start_line=3, end_line=3, env=env) if aid else None
            return {"passed": full == raw and sliced == "L3: Unicode: café — λ"}

        def archive_secret():
            # Synthetic credential, never a real account secret.
            secret = "ghp_" + "Z" * 36
            raw = f"request failed\ntoken={secret}\ntrace marker retained\n"
            aid = context_sandbox.store_output(raw, command="test", env=env)
            saved = context_sandbox.expand_output(aid, env=env) if aid else None
            exact = context_sandbox.store_output(raw, command="test", require_exact=True, env=env)
            return {"passed": bool(saved and secret not in saved and "trace marker retained" in saved and exact is None)}

        def retrieval():
            raw = "\n".join(f"worker tick {i}" for i in range(100)) + "\nERROR unique_deadlock orders_idx"
            aid = context_sandbox.store_output(raw, command="test", env=env)
            found = context_sandbox.query_output(aid, "unique_deadlock orders_idx", env=env) if aid else None
            return {"passed": bool(found and "unique_deadlock" in found and "orders_idx" in found)}

        case("failed build preserves diagnostic and location", diagnostic)
        case("archive exact round trip and line recovery", archive_exact)
        case("archive redacts secrets and rejects unsafe exact storage", archive_secret)
        case("archive search retrieves omitted evidence", retrieval)
    return {"schema": 1, "fixture_type": "synthetic", "token_count": "estimated chars/4",
            "cases": rows, "passed": all(row["passed"] for row in rows)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit a machine-readable report")
    args = parser.parse_args(argv)
    result = run_integrity_benchmark()
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for row in result["cases"]:
            print(f"{'PASS' if row['passed'] else 'FAIL'} {row['name']} ({row['elapsed_ms']} ms)")
            if row.get("error"):
                print(f"  {row['error']}")
        print("Synthetic regression checks only; not an agent or security audit.")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())

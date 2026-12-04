"""Limit Terser-owned parallel jobs during sustained Linux CPU contention.

The native probe is preferred; the stdlib fallback supports bootstrapping the
first native build and installations without compiled binaries.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import subprocess
import sys

_ROOT = Path(__file__).resolve().parent.parent


def _parse_pressure(text: str) -> float | None:
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0] != "some":
            continue
        for part in parts[1:]:
            if part.startswith("avg10="):
                try:
                    value = float(part[6:])
                    return value if math.isfinite(value) and 0 <= value <= 100 else None
                except ValueError:
                    return None
        return None
    return None


def high_cpu_pressure(env: dict[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    if sys.platform != "linux" or str(env.get("TERSER_CPU_PSI_GATE", "1")).strip().lower() in ("0", "false", "off", "no"):
        return False
    probe = _ROOT / "bin" / "terser-pressure"
    if probe.is_file():
        try:
            from runtime.config import no_window_kwargs
            result = subprocess.run([str(probe)], capture_output=True, text=True, timeout=1, check=True,
                                    **no_window_kwargs())
            if result.stdout.strip() in ("high", "normal"):
                return result.stdout.strip() == "high"
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        value = _parse_pressure(Path("/proc/pressure/cpu").read_text(encoding="ascii"))
        return value is not None and value > 40.0
    except (OSError, UnicodeError):
        return False

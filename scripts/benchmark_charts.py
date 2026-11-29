"""Render the README charts using only the standard library."""
from __future__ import annotations

from html import escape
from pathlib import Path


def _frame(height: int, title: str, desc: str, body: str) -> str:
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="{height}" viewBox="0 0 1000 {height}" role="img" aria-labelledby="title desc">
  <title id="title">{escape(title)}</title>
  <desc id="desc">{escape(desc)}</desc>
  <defs>
    <radialGradient id="background" cx="100%" cy="0%" r="112%">
      <stop stop-color="#163c48"/><stop offset=".64" stop-color="#101b2b"/><stop offset="1" stop-color="#0a101c"/>
    </radialGradient>
    <linearGradient id="teal">
      <stop stop-color="#12b8ae"/><stop offset="1" stop-color="#8bffe8"/>
    </linearGradient>
    <pattern id="dots" width="20" height="20" patternUnits="userSpaceOnUse">
      <circle cx="2" cy="2" r=".8" fill="#8cd9e5" opacity=".16"/>
    </pattern>
  </defs>
  <rect x=".5" y=".5" width="999" height="{height - 1}" rx="24" fill="url(#background)" stroke="#355469"/>
  <rect x="1" y="1" width="998" height="{height - 2}" rx="23" fill="url(#dots)"/>
  <g fill="#eafaff" font-family="Segoe UI, Helvetica, Arial, sans-serif">
{body}
  </g>
</svg>
'''


def write_charts(directory: Path, rows: list[tuple[str, int, int, float]]) -> None:
    before = sum(row[1] for row in rows)
    after = sum(row[2] for row in rows)
    saved = before - after
    percent = 100 * saved / before
    remaining_width = 438 * after / before
    overview = _frame(
        300, "Context compression",
        f"{before:,} estimated tokens before, {after:,} after, and {saved:,} saved across {len(rows)} workloads.",
        f'''    <text x="42" y="62" font-size="32" font-weight="700">Context compression</text>
    <text x="42" y="99" fill="#a8c7d6" font-size="20">{len(rows)} pooled benchmark workloads</text>
    <text x="38" y="205" fill="#99ffeb" font-size="94" font-weight="700">{percent:.1f}%</text>
    <text x="45" y="246" fill="#c7e1ea" font-size="23">{saved:,} estimated tokens saved</text>
    <line x1="469" y1="56" x2="469" y2="249" stroke="#39556b"/>
    <text x="517" y="78" fill="#c7e1ea" font-size="20">Before</text>
    <text x="955" y="78" text-anchor="end" font-size="26" font-weight="700">{before:,}</text>
    <rect x="517" y="96" width="438" height="20" rx="5" fill="#49788e"/>
    <text x="517" y="166" fill="#c7e1ea" font-size="20">After</text>
    <text x="955" y="166" fill="#99ffeb" text-anchor="end" font-size="26" font-weight="700">{after:,}</text>
    <rect x="517" y="184" width="438" height="20" rx="5" fill="#243e52"/>
    <rect x="517" y="184" width="{remaining_width:.2f}" height="20" rx="5" fill="url(#teal)"/>
    <text x="955" y="246" fill="#a8c7d6" text-anchor="end" font-size="17">Estimated tokens · shared scale</text>''',
    )
    (directory / "context-compression.svg").write_text(overview, encoding="utf-8", newline="\n")

    labels = (
        ("MCP Schema", "MCP tool schemas"),
        ("Read Funnel T0 ", "Unchanged file re-read"),
        ("Read Funnel T1 ", "Small-edit delta"),
        ("Read Funnel T2 ", "Code outline"),
        ("Read Funnel T2b ", "Documentation outline"),
        ("Stream Output", "Cargo build log"),
        ("Lossless Columnar", "Columnar JSON folding"),
        ("Command Delta", "Repeated pytest run"),
        ("SQLite FTS5", "Archive search"),
        ("SmartCrusher", "SmartCrusher JSON"),
        ("Git Lockfile", "Git lockfile diff"),
    )
    plot_x, plot_width, top, step = 369, 505, 139, 38
    bottom = top + step * len(rows)
    graph = ['    <text x="42" y="63" font-size="32" font-weight="700">Token savings by workload</text>']
    for tick in range(0, 101, 25):
        x = plot_x + plot_width * tick / 100
        graph.append(f'    <line x1="{x:g}" y1="124" x2="{x:g}" y2="{bottom}" stroke="#335368"/>')
        graph.append(f'    <text x="{x:g}" y="106" text-anchor="middle" fill="#a8c7d6" font-size="16">{tick}%</text>')
    summary = []
    for i, (name, _, _, pct) in enumerate(sorted(rows, key=lambda row: -row[3])):
        label = next((short for prefix, short in labels if name.startswith(prefix)), name)
        summary.append(f"{label}: {pct:.1f}%")
        y = top + step * i
        graph.extend((
            f'    <text x="42" y="{y + 14}" font-size="20">{escape(label)}</text>',
            f'    <rect x="{plot_x}" y="{y}" width="{plot_width * pct / 100:.2f}" height="16" rx="4" fill="url(#teal)"/>',
            f'    <text x="956" y="{y + 14}" text-anchor="end" fill="#a5ffec" font-size="20" font-weight="700">{pct:.1f}%</text>',
        ))
    chart = _frame(bottom + 29, "Token savings by workload", "; ".join(summary), "\n".join(graph))
    (directory / "benchmark-savings.svg").write_text(chart, encoding="utf-8", newline="\n")


def write_rust_speedup_chart(directory: Path, rows: list[tuple[str, float, float, float]]) -> None:
    """Render median Python vs Rust latency (ms) and speedup multiplier chart."""
    if not rows:
        return
    max_ms = max(max(py_ms, rs_ms) for _, py_ms, rs_ms, _ in rows) or 1.0
    plot_x, plot_width, top, step = 340, 500, 138, 62
    bottom = top + step * len(rows)
    graph = [
        '    <text x="42" y="60" font-size="32" font-weight="700">Native Rust vs Python latency</text>',
        '    <text x="42" y="94" fill="#a8c7d6" font-size="18">Median wall-clock time (ms, lower is faster) · same workloads, no old Python added</text>',
        '    <rect x="742" y="42" width="16" height="12" rx="3" fill="#49788e"/>',
        '    <text x="765" y="53" fill="#c7e1ea" font-size="16">Python</text>',
        '    <rect x="842" y="42" width="16" height="12" rx="3" fill="url(#teal)"/>',
        '    <text x="865" y="53" fill="#99ffeb" font-size="16">Rust</text>',
    ]
    summary = []
    for i, (label, py_ms, rs_ms, speedup) in enumerate(rows):
        summary.append(f"{label}: {py_ms:.1f}ms Python vs {rs_ms:.1f}ms Rust ({speedup:.1f}x)")
        y = top + step * i
        py_w = max(4.0, plot_width * py_ms / max_ms)
        rs_w = max(4.0, plot_width * rs_ms / max_ms)
        graph.extend((
            f'    <text x="42" y="{y + 18}" font-size="19">{escape(label)}</text>',
            f'    <rect x="{plot_x}" y="{y}" width="{py_w:.2f}" height="14" rx="4" fill="#49788e"/>',
            f'    <text x="{plot_x + py_w + 8:.2f}" y="{y + 12}" fill="#c7e1ea" font-size="15">{py_ms:.1f} ms</text>',
            f'    <rect x="{plot_x}" y="{y + 20}" width="{rs_w:.2f}" height="14" rx="4" fill="url(#teal)"/>',
            f'    <text x="{plot_x + rs_w + 8:.2f}" y="{y + 32}" fill="#99ffeb" font-size="15" font-weight="700">{rs_ms:.1f} ms</text>',
            f'    <text x="958" y="{y + 24}" text-anchor="end" fill="#a5ffec" font-size="21" font-weight="700">{speedup:.1f}x</text>',
        ))
    chart = _frame(bottom + 26, "Native Rust vs Python latency", "; ".join(summary), "\n".join(graph))
    (directory / "rust-speedup.svg").write_text(chart, encoding="utf-8", newline="\n")

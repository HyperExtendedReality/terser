from __future__ import annotations

import os
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import install


class HookLauncherExitTests(unittest.TestCase):
    def test_codex_bundle_includes_and_removes_native_helpers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "source"
            root.mkdir()
            for name in (".codex-plugin", "assets", "hooks", "rules", "runtime", "scripts", "skills", "vendor", "bin"):
                (root / name).mkdir()
            (root / "LICENSE").write_text("license", encoding="utf-8")
            (root / "codex-mcp.json").write_text('{"mcpServers":{"terser-index":{}}}', encoding="utf-8")
            for name in ("terse", "terse-hook"):
                (root / "scripts" / name).write_text("#!/bin/sh\n", encoding="utf-8")
            helpers = (install._exec_bin_name(), "terser-pressure.exe" if os.name == "nt" else "terser-pressure")
            for name in helpers:
                (root / "bin" / name).write_bytes(b"fixture")
            target = Path(tmp) / "marketplace"
            with patch.object(install, "PLUGIN_ROOT", root):
                install.build_codex_marketplace(target)
                for name in helpers:
                    self.assertEqual((target / "terser" / "bin" / name).read_bytes(), b"fixture")
                install.build_codex_marketplace(target, use_native=False)
                for name in helpers:
                    self.assertFalse((target / "terser" / "bin" / name).exists())

    @unittest.skipUnless(os.name == "nt", "Windows command launcher")
    def test_python_hook_exit_status_reaches_host(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            plugin = Path(tmp)
            (plugin / "scripts").mkdir()
            (plugin / "runtime").mkdir()
            launcher = plugin / "scripts" / "terse-hook.cmd"
            shutil.copyfile(root / "scripts" / "terse-hook.cmd", launcher)
            hook = plugin / "runtime" / "unified_hook.py"
            for code in (0, 2, 7):
                hook.write_text(f"import sys\nsys.exit({code})\n", encoding="utf-8")
                proc = subprocess.run(
                    ["cmd", "/c", str(launcher), "--host", "codex", "--event", "PreToolUse"],
                    env={**os.environ, "TERSER_PYTHON": sys.executable},
                    capture_output=True, timeout=10,
                )
                self.assertEqual(proc.returncode, code, proc.stderr)

                # Codex invokes the same launcher through PowerShell. Without an
                # explicit exit, PowerShell maps all nonzero native codes to 1.
                spec = json.loads((root / "hooks" / "codex-hooks.json").read_text(encoding="utf-8"))
                command = spec["hooks"]["PreToolUse"][0]["hooks"][0]["commandWindows"]
                ps = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                    env={**os.environ, "TERSER_PYTHON": sys.executable, "PLUGIN_ROOT": str(plugin)},
                    capture_output=True, timeout=10,
                )
                self.assertEqual(ps.returncode, code, ps.stderr)


if __name__ == "__main__":
    unittest.main()

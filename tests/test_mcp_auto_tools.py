import io
import os
import unittest
from unittest import mock

from runtime import mcp_proxy


class AutoToolsTests(unittest.TestCase):
    def test_default_never_replaces_per_tool_approval(self):
        log = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TERSER_MCP_ACCEPT_WRAPPER_APPROVAL", None)
            self.assertEqual(mcp_proxy.auto_tool_flag(log), "--eager-tools")
        self.assertIn("eager", log.getvalue())

    def test_explicit_wrapper_approval_opt_in_defers(self):
        with mock.patch.dict(os.environ, {"TERSER_MCP_ACCEPT_WRAPPER_APPROVAL": "1"}):
            self.assertEqual(mcp_proxy.auto_tool_flag(), "--defer-tools")

    def test_selection_failure_falls_back_to_eager(self):
        with mock.patch("runtime.mcp_catalog_mode.diagnostics", side_effect=RuntimeError("x")):
            self.assertEqual(mcp_proxy.auto_tool_flag(io.StringIO()), "--eager-tools")

    def test_main_accepts_auto_flag_and_passes_selected_mode(self):
        seen = {}

        class P:
            def __init__(self, args, **kw):
                seen.update(kw)

            def run(self):
                return 0

        with mock.patch.object(mcp_proxy, "_Proxy", P), mock.patch.dict(os.environ, {"TERSER_MCP_ACCEPT_WRAPPER_APPROVAL": "1"}), \
                mock.patch("sys.stderr", io.StringIO()):
            os.environ.pop("TERSER_DISABLE", None)
            self.assertEqual(mcp_proxy.main(["--auto-tools", "--", "srv"]), 0)
        self.assertTrue(seen["defer_tools"])
        self.assertFalse(seen["keep_desc"])


if __name__ == "__main__":
    unittest.main()

import tempfile
import unittest
from pathlib import Path

from runtime import doctor_capabilities, hud_diag


class HudDoctorActionTests(unittest.TestCase):
    def test_failed_actions_are_surfaced_redacted_and_ok_ones_are_not(self):
        with tempfile.TemporaryDirectory() as d:
            env = {"TERSER_HOME": d, "CLAUDE_CONFIG_DIR": d}
            hud_diag.log_action("compact", True, "fine", env)
            self.assertFalse(any("HUD actions" in l for l in doctor_capabilities.hud_lines("claude", env)))
            hud_diag.log_action("open-dashboard", False, r"failed C:\Users\someone\secret\x.py token=abc123456789", env)
            lines = [l for l in doctor_capabilities.hud_lines("claude", env) if "HUD actions" in l]
            self.assertEqual(len(lines), 1)
            self.assertNotIn("someone", lines[0])
            self.assertNotIn("abc123456789", lines[0])

    def test_non_claude_host_has_no_hud_rows(self):
        self.assertEqual(doctor_capabilities.hud_lines("codex", {}), [])


if __name__ == "__main__":
    unittest.main()

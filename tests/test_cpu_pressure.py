import unittest
from unittest.mock import patch

from runtime import cpu_pressure, index_mcp


class CpuPressureTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(cpu_pressure._parse_pressure("some avg10=40.01 avg60=12\nfull avg10=0"), 40.01)
        for data in ("full avg10=90", "some avg10=nan", "some avg10=inf", "some avg10=-1",
                     "some avg10=101", "some avg10=broken", "some avg10=broken avg10=90"):
            self.assertIsNone(cpu_pressure._parse_pressure(data))

    def test_index_gate_and_recovery(self):
        env = {"TERSER_INDEX_WORKERS": "4"}
        with patch("runtime.cpu_pressure.high_cpu_pressure", return_value=True):
            self.assertEqual(index_mcp._index_workers(10000, env), 1)
        with patch("runtime.cpu_pressure.high_cpu_pressure", return_value=False):
            self.assertEqual(index_mcp._index_workers(10000, env), 4)

    def test_probe_fallback_threshold_and_override(self):
        with patch.object(cpu_pressure.sys, "platform", "linux"), \
             patch.object(cpu_pressure.Path, "is_file", return_value=False), \
             patch.object(cpu_pressure.Path, "read_text", return_value="some avg10=40.00"):
            self.assertFalse(cpu_pressure.high_cpu_pressure({}))
        with patch.object(cpu_pressure.sys, "platform", "linux"), \
             patch.object(cpu_pressure.Path, "is_file", return_value=False), \
             patch.object(cpu_pressure.Path, "read_text", return_value="some avg10=40.01"):
            self.assertTrue(cpu_pressure.high_cpu_pressure({}))
            self.assertFalse(cpu_pressure.high_cpu_pressure({"TERSER_CPU_PSI_GATE": "0"}))
            self.assertFalse(cpu_pressure.high_cpu_pressure({"TERSER_CPU_PSI_GATE": "  OFF  "}))

    def test_missing_pressure_and_non_linux(self):
        with patch.object(cpu_pressure.sys, "platform", "linux"), \
             patch.object(cpu_pressure.Path, "is_file", return_value=False), \
             patch.object(cpu_pressure.Path, "read_text", side_effect=OSError):
            self.assertFalse(cpu_pressure.high_cpu_pressure({}))
        with patch.object(cpu_pressure.sys, "platform", "win32"):
            self.assertFalse(cpu_pressure.high_cpu_pressure({}))


if __name__ == "__main__":
    unittest.main()

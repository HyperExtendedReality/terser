import unittest

from runtime import hud_window


class HudWindowValidationTests(unittest.TestCase):
    def test_invalid_numeric_settings_do_not_crash_or_truncate(self):
        for value in (100000.5, float("inf"), float("-inf"), float("nan"), True):
            with self.subTest(value=value):
                result = hud_window.resolve(200_000, env={}, settings={"autoCompactWindow": value})
                self.assertEqual(result["window"], 200_000)
                self.assertEqual(result["source"], hud_window.SOURCE_MODEL)
                self.assertIn("ignored", result["note"])

    def test_integral_values_are_accepted_and_capped(self):
        result = hud_window.resolve(200_000, env={}, settings={"autoCompactWindow": 300_000.0})
        self.assertEqual(result["window"], 200_000)
        self.assertEqual(result["requested"], 300_000)
        self.assertEqual(result["source"], hud_window.SOURCE_SETTING)


if __name__ == "__main__":
    unittest.main()

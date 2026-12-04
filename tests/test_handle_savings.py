import unittest

from runtime import value_handles as vh
from runtime.config import estimate_tokens


class HandleSavingsTests(unittest.TestCase):
    """Savings are measured (estimated tokens), not assumed; small values show no benefit."""

    def setUp(self):
        self.store = vh.HandleStore()

    def _handle_tokens(self, value):
        hid = self.store.issue(value, session="s", source_tool="a", destination=("srv", "b"))
        return estimate_tokens(hid)

    def test_large_value_saves_estimated_tokens_small_value_does_not(self):
        big = "record," * 4000
        small = "ok"
        self.assertGreater(estimate_tokens(big) - self._handle_tokens(big), 1000)
        self.assertLessEqual(estimate_tokens(small) - self._handle_tokens(small), 0)

    def test_handle_never_reveals_value_and_is_session_bound(self):
        hid = self.store.issue("TOPSECRET" * 10, session="s", source_tool="a", destination=("srv", "b"))
        self.assertNotIn("TOPSECRET", hid)
        with self.assertRaises(vh.HandleError) as ctx:
            self.store.resolve(hid, session="other", destination=("srv", "b"))
        self.assertEqual(ctx.exception.code, "wrong_session")


if __name__ == "__main__":
    unittest.main()

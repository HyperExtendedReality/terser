import unittest

from runtime import analytics


def _stats(**kw):
    st = analytics.SessionStats(path="", host="claude")
    for k, v in kw.items():
        setattr(st, k, v)
    return st


class CacheLivenessTests(unittest.TestCase):
    def test_no_cache_activity_is_not_warm(self):
        r = analytics.provider_cache_liveness(_stats(started=100.0, ended=100.0), now=110.0)
        self.assertFalse(r["warm"])

    def test_countdown_decreases_and_expires(self):
        st = _stats(started=1000.0, ended=1000.0, cache_read=10)
        self.assertEqual(analytics.provider_cache_liveness(st, now=1060.0)["remaining_s"], 240)
        r = analytics.provider_cache_liveness(st, now=1400.0)
        self.assertEqual((r["warm"], r["remaining_s"]), (False, 0))

    def test_new_turn_reanchors_countdown(self):
        st = _stats(started=1000.0, ended=1000.0, cache_read=10)
        st.request_usage = [(0, 1500.0)]
        self.assertEqual(analytics.provider_cache_liveness(st, now=1510.0)["remaining_s"], 290)

    def test_clock_moving_backwards_never_extends_ttl(self):
        st = _stats(started=1000.0, ended=1000.0, cache_write=5)
        self.assertEqual(analytics.provider_cache_liveness(st, now=500.0)["remaining_s"], 300)

    def test_gemini_ttl_differs(self):
        st = _stats(started=1000.0, ended=1000.0, cache_read=1, model="gemini-x")
        self.assertEqual(analytics.provider_cache_liveness(st, now=1000.0)["ttl_s"], 120)


if __name__ == "__main__":
    unittest.main()

import json
import unittest
from unittest.mock import patch

from runtime import firecrawl_local, web_fetch

MD = "# Title\n\n" + "".join(f"## Part {i}\n" + "alpha " * 80 + "\n\n" for i in range(20)) + "## Install\n\npip install widget\n"


class EndpointTests(unittest.TestCase):
    def test_only_loopback_http_is_accepted(self):
        self.assertEqual(firecrawl_local.endpoint(None), "http://127.0.0.1:3002")
        self.assertEqual(firecrawl_local.endpoint("http://localhost:3002/"), "http://localhost:3002")
        for bad in ("https://api.firecrawl.dev", "http://10.0.0.5:3002", "http://127.0.0.1@evil.test",
                    "http://user:pw@127.0.0.1:3002", "file:///x"):
            self.assertIsNone(firecrawl_local.endpoint(bad), bad)


class ScrapeTests(unittest.TestCase):
    def _scrape(self, reply):
        with patch.object(firecrawl_local, "_post", side_effect=reply if isinstance(reply, list) else [reply]):
            return firecrawl_local.scrape("https://ex.test/p", "http://127.0.0.1:3002", {})

    def test_returns_markdown(self):
        out = self._scrape({"success": True, "data": {"markdown": MD, "metadata": {"title": "T", "statusCode": 200}}})
        self.assertEqual(out["title"], "T")
        self.assertIn("pip install widget", out["markdown"])

    def test_rejects_cloud_blocked_error_and_empty(self):
        for reply in (
            {"data": {"markdown": MD, "source": "firecrawl-cloud"}},
            {"data": {"markdown": MD, "blocked": True}},
            {"data": {"markdown": MD, "metadata": {"statusCode": 403}}},
            {"data": {"markdown": "  "}},
            {"success": False},
            {"_http": 500},
            None,
        ):
            self.assertIsNone(self._scrape(reply), reply)

    def test_retries_without_optional_params_on_400(self):
        out = self._scrape([{"_http": 400}, {"data": {"markdown": MD}}])
        self.assertIsNotNone(out)


class FetchBackendTests(unittest.TestCase):
    def setUp(self):
        firecrawl_local.reset_state()
        self.addCleanup(firecrawl_local.reset_state)
        self.env = {"TERSER_HOME": ""}

    def _run(self, **kw):
        with patch("runtime.context_sandbox.store_output", return_value="aid") as store, \
             patch("runtime.context_sandbox.query_output", return_value=None), \
             patch("runtime.context_sandbox.retrieval_hint", return_value="hint"), \
             patch("runtime.config.record_savings") as savings:
            res = web_fetch.fetch_and_index({"url": "https://ex.test/p"}, env=self.env)
        return res, store, savings

    def test_uses_firecrawl_markdown_when_available(self):
        with patch.object(firecrawl_local, "ensure_running", return_value="http://127.0.0.1:3002"), \
             patch.object(firecrawl_local, "scrape", return_value={"markdown": MD, "title": "T", "status": 200}), \
             patch("runtime.web_fetch_policy.open_hop", side_effect=AssertionError("urllib must not run")), patch("runtime.web_fetch._resolve", return_value=["93.184.216.34"]):
            res, store, _ = self._run()
        self.assertEqual(res["backend"], "firecrawl")
        self.assertTrue(any("Install" in line for line in res["outline"]))
        self.assertEqual(store.call_args.args[0], MD)
        self.assertIn("via firecrawl-local", web_fetch.format_response(res))

    def test_falls_back_to_urllib_when_unavailable(self):
        for base in (None, "http://127.0.0.1:3002"):  # server absent / server returned nothing usable
            with patch.object(firecrawl_local, "ensure_running", return_value=base), \
                 patch.object(firecrawl_local, "scrape", return_value=None), \
                 patch("runtime.web_fetch_policy.open_hop", side_effect=OSError("down")), patch("runtime.web_fetch._resolve", return_value=["93.184.216.34"]):
                res, _, _ = self._run()
            self.assertIn("Fetch failed", res["error"])

    def test_urllib_mode_never_touches_firecrawl(self):
        self.env["TERSER_WEB_FETCH_BACKEND"] = "urllib"
        with patch.object(firecrawl_local, "ensure_running", side_effect=AssertionError("must not probe")), \
             patch("runtime.web_fetch_policy.open_hop", side_effect=OSError("down")), patch("runtime.web_fetch._resolve", return_value=["93.184.216.34"]):
            res, _, _ = self._run()
        self.assertIn("Fetch failed", res["error"])


class EnsureRunningTests(unittest.TestCase):
    def setUp(self):
        firecrawl_local.reset_state()
        self.addCleanup(firecrawl_local.reset_state)

    def test_non_loopback_config_is_ignored_without_probe(self):
        with patch.object(firecrawl_local, "is_up", side_effect=AssertionError("no probe")):
            self.assertIsNone(firecrawl_local.ensure_running({"web_fetch_firecrawl_url": "https://api.firecrawl.dev"}, {}))

    def test_no_binary_means_no_spawn_and_failure_is_memoized(self):
        with patch.object(firecrawl_local, "is_up", return_value=False) as up, \
             patch.object(firecrawl_local, "binary", return_value=None), \
             patch.object(firecrawl_local, "_spawn", side_effect=AssertionError("no spawn")):
            self.assertIsNone(firecrawl_local.ensure_running({}, {}))
            self.assertIsNone(firecrawl_local.ensure_running({}, {}))
        self.assertEqual(up.call_count, 1)

    def test_autostart_disabled_does_not_spawn(self):
        with patch.object(firecrawl_local, "is_up", return_value=False), \
             patch.object(firecrawl_local, "binary", return_value="/bin/fc"), \
             patch.object(firecrawl_local, "_spawn", side_effect=AssertionError("no spawn")):
            self.assertIsNone(firecrawl_local.ensure_running({"web_fetch_firecrawl_autostart": False}, {}))

    def test_spawn_forces_cloud_off_and_drops_api_key(self):
        with patch("subprocess.Popen") as popen:
            self.assertTrue(firecrawl_local._spawn("/bin/fc", {"FIRECRAWL_API_KEY": "k", "PATH": "x"}))
        env = popen.call_args.kwargs["env"]
        self.assertEqual(env["FIRECRAWL_CLOUD"], "off")
        self.assertNotIn("FIRECRAWL_API_KEY", env)
        self.assertEqual(popen.call_args.args[0], ["/bin/fc", "serve"])


class DoctorTests(unittest.TestCase):
    def test_lines_report_state(self):
        from runtime import doctor_capabilities as dc

        base = {"backend": "auto", "endpoint": "http://127.0.0.1:3002", "binary": None,
                "running": False, "cloud_off": False, "chrome": False}
        cases = [({"running": True}, "PASS"), ({"binary": "/x"}, "starts on first"),
                 ({}, "not installed"), ({"backend": "urllib"}, "disabled"), ({"endpoint": None}, "not loopback")]
        for patch_vals, needle in cases:
            with patch.object(firecrawl_local, "status", return_value={**base, **patch_vals}):
                self.assertIn(needle, " ".join(dc.firecrawl_lines({})), patch_vals)


if __name__ == "__main__":
    unittest.main()

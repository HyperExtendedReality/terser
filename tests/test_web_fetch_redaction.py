import io
import unittest
import urllib.error
from email.message import Message
from unittest.mock import patch

from runtime import web_fetch


class _Response:
    def __init__(self):
        self.headers = Message()
        self.headers["Content-Type"] = "text/plain; charset=utf-8"

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self, size):
        return b"content" * 1000

    def geturl(self):
        return "https://redirectuser:redirectpass@example.test/end?key=redirectsecret#fragmentsecret"


class WebFetchRedactionTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict("os.environ", {"TERSER_WEB_FETCH_BACKEND": "urllib"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_redacts_url_in_response_archive_and_metrics(self):
        url = "https://user:pass@example.test/start?token=secret#private"
        with patch("runtime.web_fetch_policy.open_hop", return_value=_Response()), \
             patch("runtime.web_fetch._resolve", return_value=["93.184.216.34"]), \
             patch("runtime.context_sandbox.store_output", return_value="archive") as store, \
             patch("runtime.context_sandbox.retrieval_hint", return_value="hint"), \
             patch("runtime.config.record_savings") as savings:
            result = web_fetch.fetch_and_index({"url": url})
        self.assertEqual(result["url"], "https://example.test/end?[redacted]#[redacted]")
        self.assertEqual(store.call_args.kwargs["command"], "web:https://example.test/end?[redacted]#[redacted]")
        self.assertNotIn("redirectsecret", str(savings.call_args))
        self.assertNotIn("redirectpass", str(result))

    def test_error_messages_do_not_reveal_urls_in_exception(self):
        url = "https://user:password@example.test/path?token=secret#private"
        error = urllib.error.URLError("redirect https://other.test/?token=othersecret")
        with patch("runtime.web_fetch_policy.open_hop", side_effect=error), \
             patch("runtime.web_fetch._resolve", return_value=["93.184.216.34"]):
            result = web_fetch.fetch_and_index({"url": url})
        for secret in ("user", "password", "secret", "private", "othersecret"):
            self.assertNotIn(secret, str(result))
        self.assertIn("URLError", result["error"])

    def test_http_error_redacts_credentials(self):
        url = "https://u:p@example.test/path?api_key=value"
        error = urllib.error.HTTPError(url, 403, "denied", {}, io.BytesIO())
        with patch("runtime.web_fetch_policy.open_hop", side_effect=error), \
             patch("runtime.web_fetch._resolve", return_value=["93.184.216.34"]):
            result = web_fetch.fetch_and_index({"url": url})
        error.close()
        self.assertEqual(result["error"], "HTTP 403 for https://example.test/path?[redacted]")


if __name__ == "__main__":
    unittest.main()

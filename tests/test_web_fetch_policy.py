import io
import unittest
import urllib.error
from email.message import Message
from unittest.mock import patch

from runtime import web_fetch, web_fetch_policy as wfp

PUBLIC = ["93.184.216.34"]


class Resp:
    def __init__(self, body=b"hello", ctype="text/plain; charset=utf-8", url="https://pub.test/"):
        self.headers = Message()
        self.headers["Content-Type"] = ctype
        self.body, self.url = body, url

    def __enter__(self): return self
    def __exit__(self, *a): pass
    def read(self, n): return self.body
    def geturl(self): return self.url


def redirect(location, code=302):
    m = Message()
    m["Location"] = location
    return urllib.error.HTTPError("https://x/", code, "moved", m, io.BytesIO())


class PolicyTests(unittest.TestCase):
    def check(self, host_ips, url="http://h.test/", policy=None):
        return wfp.validate_destination(url, policy or wfp.FetchPolicy(), lambda h, p: host_ips)

    def test_blocks_non_public_ipv4_ipv6_and_mapped(self):
        for ips in (["127.0.0.1"], ["10.0.0.5"], ["169.254.169.254"], ["::1"], ["fd00::1"], ["::ffff:127.0.0.1"], ["0.0.0.0"], ["93.184.216.34", "192.168.1.2"]):
            with self.assertRaises(wfp.FetchBlocked, msg=ips):
                self.check(ips)
        self.assertEqual(self.check(PUBLIC)[1], PUBLIC[0])

    def test_allow_list_hosts_suffix_and_cidr(self):
        pol = wfp.load_policy({"TERSER_WEB_FETCH_ALLOW_PRIVATE": "wiki.corp, .intranet.test, 10.1.0.0/16"})
        self.check(["10.0.0.5"], "http://wiki.corp/", pol)
        self.check(["10.0.0.5"], "http://a.intranet.test/", pol)
        self.check(["10.1.2.3"], "http://other/", pol)
        with self.assertRaises(wfp.FetchBlocked):
            self.check(["10.2.0.1"], "http://other/", pol)

    def test_scheme_and_resolution_failures(self):
        for url in ("file:///etc/passwd", "ftp://h/x", "http:///nohost"):
            with self.assertRaises(wfp.FetchBlocked):
                wfp.validate_destination(url, wfp.FetchPolicy(), lambda h, p: PUBLIC)
        def boom(h, p): raise OSError("nx")
        with self.assertRaises(wfp.FetchBlocked):
            wfp.validate_destination("http://h/", wfp.FetchPolicy(), boom)

    def test_redirect_to_private_is_blocked_per_hop_and_dns_changes(self):
        answers = {"pub.test": PUBLIC, "evil.test": ["127.0.0.1"]}
        resolver = lambda h, p: answers[h]
        calls = []
        def hop(req, ip, timeout, proxied):
            calls.append((req.full_url, ip))
            if "pub.test" in req.full_url:
                raise redirect("http://evil.test/admin?token=s3cret")
            return Resp()
        with patch("runtime.web_fetch_policy.open_hop", hop), self.assertRaises(wfp.FetchBlocked):
            wfp.fetch_with_policy("http://pub.test/", headers={}, timeout=1, policy=wfp.FetchPolicy(), resolver=resolver)
        self.assertEqual(calls, [("http://pub.test/", PUBLIC[0])])  # pinned to the validated address

    def test_proxy_applies_per_hop_and_does_not_pin_but_still_validates_each_hop(self):
        seen = []
        def hop(req, ip, timeout, proxied):
            seen.append((req.full_url, proxied))
            if "pub.test" in req.full_url:
                raise redirect("http://evil.test/admin")
            return Resp()
        answers = {"pub.test": PUBLIC, "evil.test": ["10.0.0.5"]}
        with patch("runtime.web_fetch_policy._proxy_for", return_value=True),              patch("runtime.web_fetch_policy.open_hop", hop), self.assertRaises(wfp.FetchBlocked):
            wfp.fetch_with_policy("http://pub.test/", headers={}, timeout=1, policy=wfp.FetchPolicy(), resolver=lambda h, p: answers[h])
        self.assertEqual(seen, [("http://pub.test/", True)])  # private redirect refused before the proxy is used
        with patch("runtime.web_fetch_policy._proxy_for", return_value=True),              patch("runtime.web_fetch_policy.open_hop", return_value=Resp()):
            result = wfp.fetch_with_policy("http://pub.test/", headers={}, timeout=1, policy=wfp.FetchPolicy(), resolver=lambda h, p: PUBLIC)
        self.assertFalse(result.destination_verified)  # proxy resolves DNS itself: address pin cannot be claimed

    def test_proxy_detection_honours_env_and_bypass(self):
        with patch("urllib.request.getproxies", return_value={"http": "http://proxy:3128"}),              patch("urllib.request.proxy_bypass", return_value=False):
            self.assertTrue(wfp._proxy_for("http://pub.test/"))
            self.assertFalse(wfp._proxy_for("https://pub.test/"))
        with patch("urllib.request.getproxies", return_value={"http": "http://proxy:3128"}),              patch("urllib.request.proxy_bypass", return_value=True):
            self.assertFalse(wfp._proxy_for("http://pub.test/"))

    def test_redirect_limit_and_relative_redirect(self):
        n = {"i": 0}
        def hop(req, ip, timeout, proxied):
            n["i"] += 1
            raise redirect("/again")
        with patch("runtime.web_fetch_policy.open_hop", hop), self.assertRaises(wfp.FetchBlocked):
            wfp.fetch_with_policy("http://pub.test/", headers={}, timeout=1, policy=wfp.FetchPolicy(max_redirects=3), resolver=lambda h, p: PUBLIC)
        self.assertEqual(n["i"], 4)

    def test_fetch_and_index_refuses_private_without_leaking_url_secrets(self):
        with patch.dict("os.environ", {"TERSER_WEB_FETCH_BACKEND": "urllib"}), patch("runtime.web_fetch._resolve", return_value=["127.0.0.1"]):
            res = web_fetch.fetch_and_index({"url": "http://u:pw@localhost:8080/p?api_key=zzz"})
        self.assertIn("refused", res["error"])
        for leak in ("pw", "zzz", "api_key"):
            self.assertNotIn(leak, res["error"])

    def test_allowed_intranet_fetch_and_provenance(self):
        env = {"TERSER_WEB_FETCH_BACKEND": "urllib", "TERSER_WEB_FETCH_ALLOW_PRIVATE": "wiki.corp"}
        with patch.dict("os.environ", env), patch("runtime.web_fetch._resolve", return_value=["10.0.0.9"]), \
             patch("runtime.web_fetch_policy.open_hop", return_value=Resp(b"<html><body><p>hi there</p></body></html>", "text/html; charset=utf-8")), \
             patch("runtime.context_sandbox.store_output", return_value="abc123abc123"), patch("runtime.context_sandbox.retrieval_hint", return_value="h"):
            res = web_fetch.fetch_and_index({"url": "http://wiki.corp/page"}, env=env)
        self.assertEqual(res["archive_id"], "abc123abc123")
        self.assertEqual(len(res["source_sha256"]), 64)
        self.assertTrue(res["transformed"])

    def test_binary_rejected_and_meta_charset(self):
        env = {"TERSER_WEB_FETCH_BACKEND": "urllib"}
        with patch.dict("os.environ", env), patch("runtime.web_fetch._resolve", return_value=PUBLIC), \
             patch("runtime.web_fetch_policy.open_hop", return_value=Resp(b"\x89PNG\x00\x00", "image/png")):
            self.assertIn("Non-text", web_fetch.fetch_and_index({"url": "http://pub.test/i.png"}, env=env)["error"])
        html = '<html><head><meta charset="iso-8859-1"></head><body>caf\xe9</body></html>'.encode("latin-1")
        self.assertIn("café", web_fetch._decode(html, "", "text/html"))


if __name__ == "__main__":
    unittest.main()


class SizeLimitTests(unittest.TestCase):
    def test_oversized_response_is_flagged_truncated_and_not_called_byte_exact(self):
        env = {"TERSER_WEB_FETCH_BACKEND": "urllib"}
        big = b"<html><body><p>" + b"word " * 20 + b"</p></body></html>"
        with patch.dict("os.environ", env), patch("runtime.web_fetch._resolve", return_value=PUBLIC), \
             patch("runtime.web_fetch._MAX_BYTES", 40), \
             patch("runtime.web_fetch_policy.open_hop", return_value=Resp(big, "text/html; charset=utf-8")), \
             patch("runtime.context_sandbox.store_output", return_value="abc123abc123") as store, \
             patch("runtime.context_sandbox.retrieval_hint", return_value="h"):
            res = web_fetch.fetch_and_index({"url": "http://pub.test/big"}, env=env)
        self.assertTrue(res["truncated"])
        self.assertIn("truncated", res["archive_description"])
        self.assertIn("not byte-exact", res["archive_description"])
        stored = store.call_args[0][0] if store.call_args[0] else ""
        self.assertLessEqual(len(str(stored)), 200)

    def test_utf8_multibyte_and_unknown_charset_do_not_crash(self):
        self.assertIn("日本語", web_fetch._decode("<p>日本語</p>".encode("utf-8"), "utf-8", "text/html"))
        self.assertIsInstance(web_fetch._decode(b"<p>\xff\xfe ok</p>", "no-such-charset", "text/html"), str)

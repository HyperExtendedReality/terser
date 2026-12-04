import tempfile
import unittest

from runtime import context_sandbox as sb
from runtime import web_fetch

FIXTURES = [
    ("<html><body><h1>Install</h1><p>Run <code>pip install foo</code> first.</p><h2>Config</h2><ul><li>alpha<ul><li>nested-beta</li></ul></li></ul></body></html>", "nested-beta", "nested-beta"),
    ("<table><tr><th>Flag</th><th>Meaning</th></tr><tr><td>--zeta</td><td>enables zeta mode</td></tr></table>", "zeta mode", "enables zeta mode"),
    ("<pre>def f():\n    return 'quux'\n</pre>", "quux", "return 'quux'"),
    ("<p>See <a href='/docs/guide?session=abc'>the guide</a> and <img alt='diagram of flow' src=x></p>", "diagram", "diagram of flow"),
]


class WebQualityTests(unittest.TestCase):
    def test_retrieval_recall_on_fixtures(self):
        hits = 0
        with tempfile.TemporaryDirectory() as t:
            env = {"TERSER_HOME": t}
            for html, query, expect in FIXTURES:
                text = web_fetch._to_text(html, "text/html")
                aid = sb.store_output(text, command="web:t", env=env, session_id="s", workspace=t)
                out = sb.query_output(aid, query, env=env) or ""
                hits += expect in out
        self.assertEqual(hits, len(FIXTURES))

    def test_nested_list_indent_inline_code_and_redacted_relative_query(self):
        text = web_fetch._to_text(FIXTURES[0][0] + "<a href='/x?k=secretv'>l</a>", "text/html")
        self.assertIn("  - nested-beta", text)
        self.assertIn("`pip install foo`", text)
        self.assertNotIn("secretv", text)

    def test_client_rendered_detection(self):
        shell = '<html><body><div id="root"></div><script src="/app.js"></script></body></html>'
        self.assertTrue(web_fetch._looks_client_rendered(shell, web_fetch._to_text(shell, "text/html")))
        full = "<p>" + "word " * 100 + "</p>"
        self.assertFalse(web_fetch._looks_client_rendered(full, web_fetch._to_text(full, "text/html")))


if __name__ == "__main__":
    unittest.main()

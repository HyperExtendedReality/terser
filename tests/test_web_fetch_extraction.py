import unittest

from runtime import web_fetch


class WebExtractionTests(unittest.TestCase):
    def test_structured_html_and_sensitive_link(self):
        page = '''<html><h2>Nested <em>heading</em></h2>
        <p>Read <a href="https://user:secret@example.org/docs?token=secret">docs</a>.</p>
        <table><tr><th>Name</th><th>Value</th></tr><tr><td>A</td><td>2</td></tr></table>
        <pre><code>if x &lt; 2:\n    print(x)</code></pre><script>private junk</script></html>'''
        text = web_fetch._to_text(page, "text/html")
        self.assertIn("## Nested heading", text)
        self.assertIn("docs (https://example.org/docs?[redacted])", text)
        self.assertIn("Name | Value", text)
        self.assertIn("if x < 2:\n    print(x)", text)
        self.assertNotIn("secret", text)
        self.assertNotIn("private junk", text)

    def test_plain_content_and_malformed_html(self):
        raw = '{"answer": 42}'
        self.assertEqual(web_fetch._to_text(raw, "application/json"), raw)
        self.assertIn("Hello world", web_fetch._to_text("<p>Hello <b>world", "text/html"))

    def test_explicit_non_html_type_preserves_html_like_text(self):
        raw = '{"example":"<p>literal</p>"}'
        self.assertEqual(web_fetch._to_text(raw, "application/json; charset=utf-8"), raw)
        self.assertEqual(web_fetch._to_text("<p>literal</p>", "text/plain"), "<p>literal</p>")

    def test_code_blank_lines_are_preserved(self):
        text = web_fetch._to_text("<pre>first\n\n\n    second</pre>", "text/html")
        self.assertIn("first\n\n\n    second", text)


if __name__ == "__main__":
    unittest.main()

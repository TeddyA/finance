"""Offline tests for links.py."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(__file__))
import links as L  # noqa: E402


def run(argv):
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = L.main(argv)
    return code, json.loads(buf.getvalue())


def registry(d, obj):
    path = os.path.join(d, "links.json")
    with open(path, "w") as f:
        json.dump(obj, f)
    return path


class Registry(unittest.TestCase):
    def test_default_template_when_no_registry(self):
        t, o = L.load_registry(None)
        self.assertEqual(t, L.DEFAULT_TEMPLATE)
        self.assertEqual(o, {})

    def test_template_and_override(self):
        out = L.resolve(["XLP", "BRK/B", "ASML"], L.DEFAULT_TEMPLATE, {"ASML": "https://example.test/asml"})
        self.assertEqual(out["XLP"], "https://finance.yahoo.com/quote/XLP")
        self.assertEqual(out["BRK/B"], "https://finance.yahoo.com/quote/BRK%2FB")   # quoted: no path injection
        self.assertEqual(out["ASML"], "https://example.test/asml")

    def test_rejects_non_https_and_bad_template(self):
        with tempfile.TemporaryDirectory() as d:
            for obj in ({"template": "http://x.test/{ticker}"}, {"template": "https://x.test/static"},
                        {"links": {"A": "javascript:alert(1)"}}, {"links": ["not", "an", "object"]}):
                with self.assertRaises(L.ToolError):
                    L.load_registry(registry(d, obj))

    def test_missing_file_is_a_clear_error(self):
        with self.assertRaises(L.ToolError) as c:
            L.load_registry("/nonexistent/links.json")
        self.assertEqual(c.exception.code, "FILE")


class Cli(unittest.TestCase):
    def test_get_returns_links_and_marks_overrides(self):
        with tempfile.TemporaryDirectory() as d:
            reg = registry(d, {"links": {"ASML": "https://example.test/asml"}})
            code, out = run(["get", "--tickers", "XLP, ASML", "--registry", reg])
            self.assertEqual(code, 0)
            self.assertEqual(out["data"]["links"]["ASML"], "https://example.test/asml")
            self.assertEqual(out["data"]["links"]["XLP"], "https://finance.yahoo.com/quote/XLP")
            self.assertEqual(out["data"]["from_override"], ["ASML"])

    def test_get_needs_tickers(self):
        code, out = run(["get", "--tickers", " , "])
        self.assertEqual(code, 2)
        self.assertFalse(out["ok"])

    def test_check_and_describe(self):
        code, out = run(["check"])
        self.assertTrue(out["data"]["valid"])
        code, out = run(["describe"])
        self.assertEqual({c["name"] for c in out["data"]["commands"]}, set(L.COMMANDS))


if __name__ == "__main__":
    unittest.main()

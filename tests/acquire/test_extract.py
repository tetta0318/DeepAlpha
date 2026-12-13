"""6A-06: text extraction, truncation limits and the external PDF command."""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401
from deepalpha.acquire import TransportError
from deepalpha.acquire.extract import extract

URL = "https://example.com/dir/page"
HTML = """<html><head><title> My   Title </title><meta charset="utf-8"><style>p{}</style></head>
<body><script>var x = "hidden";</script><noscript>nojs</noscript>
<h1>Head</h1><p>Hello   <b>world</b>
 again.</p><ul><li>one</li><li>two</li></ul>
<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>
<p><a href="../rel">Rel</a> <a href="javascript:x()">JS</a> <a href="https://e.org/"></a><img src="a.png" alt="pic"></p>
<pre>  keep
    this</pre><p>line<br>break</p></body></html>"""
EXPECTED = """# Head

Hello world again.

- one

- two

A | B

1 | 2

[Rel](https://example.com/rel) JS [https://e.org/](https://e.org/)

  keep
    this

line
break
"""


def run(body, ctype, limit=50000, command=None):
    return extract(body, ctype, URL, limit, command)


def code(body, ctype, **kw):
    with unittest.TestCase().assertRaises(TransportError) as ctx:
        run(body, ctype, **kw)
    return ctx.exception.code


class ExtractTests(unittest.TestCase):
    def test_html_text_and_title(self):
        kind, charset, title, text, truncated = run(HTML.encode(), "text/html; charset=utf-8")
        self.assertEqual((kind, charset, title, truncated), ("html", "utf-8", "My Title", False))
        self.assertEqual(text.split(), EXPECTED.split())  # tokens first, then layout
        self.assertNotIn("hidden", text)
        self.assertNotIn("nojs", text)
        self.assertNotIn("javascript", text)
        self.assertNotIn("pic", text)
        self.assertTrue(text.endswith("\n") and not text.endswith("\n\n"))
        self.assertNotIn("\n\n\n", text)
        self.assertEqual(run(HTML.encode(), "text/html")[3], text)  # deterministic

    def test_html_layout_exact(self):
        text = run(HTML.encode(), "text/html")[3]
        self.assertEqual(text, EXPECTED)

    def test_charsets(self):
        sjis = "<html><head><meta charset='Shift_JIS'></head><body>日本語</body></html>".encode("shift_jis")
        self.assertEqual((run(sjis, "text/html")[1], "日本語" in run(sjis, "text/html")[3]), ("Shift_JIS", True))
        meta = '<meta http-equiv="Content-Type" content="text/html; charset=euc-jp"><p>日本</p>'.encode("euc-jp")
        self.assertIn("日本", run(meta, "text/html")[3])
        both = "<meta charset='utf-8'><p>日本語</p>".encode("shift_jis")
        self.assertIn("日本語", run(both, "text/html; charset=shift_jis")[3])
        self.assertEqual(run(b"<p>x</p>", "text/html; charset=nonsense")[1], "utf-8")
        self.assertEqual(run(b"a\r\nb\rc", "text/plain")[3], "a\nb\nc")
        self.assertIn("�", run(b"\xff\xfe ok", "text/plain")[3])

    def test_text_json(self):
        self.assertEqual(run(b" plain text ", "text/markdown")[3], " plain text ")
        kind, _, _, text, _ = run('{"b": "日本", "a": [1]}'.encode(), "application/json")
        self.assertEqual((kind, text), ("json", json.dumps({"b": "日本", "a": [1]}, ensure_ascii=False, indent=2)))
        for body in (b"{bad", b"", b"\xff"):
            self.assertEqual(code(body, "application/json"), "acquire_extract_failed")
        self.assertEqual(code(b"[" * 100000, "application/json"), "acquire_extract_failed")

    def test_truncation_by_chars(self):
        _, _, _, text, truncated = run(b"x" * 1000, "text/plain", limit=100)
        self.assertEqual((len(text), truncated), (100, True))
        _, _, _, text, truncated = run(b"x" * 100, "text/plain", limit=100)
        self.assertEqual((len(text), truncated), (100, False))
        text = run(("<p>" + "word " * 500 + "</p>").encode(), "text/html", limit=50)[3]
        self.assertLessEqual(len(text), 50)

    def test_truncation_by_bytes_with_four_byte_characters(self):
        body = ("\U00010348" * 500000).encode()
        _, _, _, text, truncated = run(body, "text/plain", limit=2000000)
        self.assertTrue(truncated)
        self.assertLessEqual(len(text.encode()), 1800000)
        self.assertEqual(len(text), 450000)

    def test_unsupported_and_empty(self):
        self.assertEqual(code(b"x", "image/png"), "acquire_type_unsupported")
        self.assertEqual(code(b"  ", "text/plain"), "acquire_empty")


class PdfTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def command(self, source):
        script = Path(self.dir.name) / "conv.py"
        script.write_text(source)
        return [sys.executable, str(script), "{input}"]

    def pdf(self, source, limit=1000):
        return run(b"%PDF-fake", "application/pdf", limit=limit, command=self.command(source))

    def test_success_and_form_feeds(self):
        kind, _, _, text, _ = self.pdf("import sys;print(open(sys.argv[1],'rb').read().decode()+'\\fpage2')")
        self.assertEqual(kind, "pdf")
        self.assertIn("%PDF-fake", text)
        self.assertNotIn("\f", text)
        self.assertIn("\n\npage2", text)

    def test_child_environment_and_cwd(self):
        text = self.pdf("import os,sys,json\nprint(json.dumps([sorted(os.environ), os.environ['PATH'],"
                        " os.environ['LANG'], os.getcwd(), os.path.dirname(sys.argv[1]), sys.stdin.read()]))")[3]
        keys, path, lang, cwd, folder, stdin = json.loads(text)
        self.assertEqual((keys, path, lang, stdin), (["LANG", "PATH"], "/bin:/usr/bin", "C.UTF-8", ""))
        self.assertEqual(Path(cwd).resolve(), Path(folder).resolve())

    def test_failures_map_to_extract_failed(self):
        self.assertEqual(code_for(self.command("import sys;print('x');sys.exit(1)")), "acquire_extract_failed")
        self.assertEqual(code_for(self.command("print('x'*100000)"), limit=1000), "acquire_extract_failed")

    def test_timeout_kills_process_group(self):
        marker = Path(self.dir.name) / "alive"
        source = ("import subprocess,sys,time\nsubprocess.Popen([sys.executable,'-c',"
                  f"'import time;time.sleep(1.5);open({str(marker)!r},\"w\")'])\ntime.sleep(30)")
        started = time.monotonic()
        with mock.patch("deepalpha.acquire.extract.PDF_TIMEOUT", 0.5):
            self.assertEqual(code_for(self.command(source)), "acquire_extract_failed")
        self.assertLess(time.monotonic() - started, 5)
        time.sleep(2)
        self.assertFalse(marker.exists())

    def test_no_command(self):
        self.assertEqual(code(b"%PDF", "application/pdf"), "acquire_type_unsupported")


def code_for(command, limit=1000):
    with unittest.TestCase().assertRaises(TransportError) as ctx:
        run(b"%PDF", "application/pdf", limit=limit, command=command)
    return ctx.exception.code


if __name__ == "__main__":
    unittest.main()

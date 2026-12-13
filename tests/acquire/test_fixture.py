"""FixtureTransport and VirtualClock: manifest replies, call log and a clock shared across processes."""

import json
import tempfile
import unittest
from pathlib import Path

import helpers
from deepalpha.acquire import Fetcher, FixtureTransport, TransportError, VirtualClock
from support.fake_web import catalog, forbid_network, manifest


class FixtureTests(unittest.TestCase):
    def setUp(self):
        guard = forbid_network()
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def get(self, transport, url, max_bytes=1000):
        return transport.get(url, {"User-Agent": "x"}, timeout=5, deadline=1e18, max_bytes=max_bytes)

    def test_responses_errors_oversize_and_log(self):
        (self.dir / "b.html").write_bytes(b"<p>file</p>")
        path = manifest(self.dir, {
            "https://example.com/a": {"status": 200, "headers": {"Content-Type": "text/html"}, "body_text": "hello"},
            "https://example.com/f": {"status": 200, "headers": {}, "body_file": "b.html"},
            "https://example.com/e": {"status": 0, "headers": {}, "body_text": "", "error": "acquire_timeout"}})
        transport = FixtureTransport(path)
        response = self.get(transport, "https://example.com/a")
        self.assertEqual((response.status, response.headers, response.body), (200, {"content-type": "text/html"}, b"hello"))
        self.assertEqual(self.get(transport, "https://example.com/f").body, b"<p>file</p>")
        small = self.get(transport, "https://example.com/a", max_bytes=2)
        self.assertEqual((small.body, small.oversize), (b"he", True))
        for url, code in (("https://example.com/e", "acquire_timeout"), ("https://example.com/none", "acquire_connection_error")):
            with self.assertRaises(TransportError) as ctx:
                self.get(transport, url)
            self.assertEqual(ctx.exception.code, code)
        lines = [json.loads(line) for line in (self.dir / "web-calls.jsonl").read_text().splitlines()]
        self.assertEqual(len(lines), 5)
        self.assertEqual(lines[0], {"url": "https://example.com/a", "headers": {"User-Agent": "x"}})

    def test_clock_is_monotonic_across_instances(self):
        path = manifest(self.dir, {})
        first = VirtualClock(path)
        start = first.now()
        first.sleep(30)
        second = VirtualClock(path)
        self.assertEqual((second.now() - start).total_seconds(), 30)
        self.assertEqual(start.isoformat(), "2026-01-01T00:00:00+00:00")
        self.assertEqual((VirtualClock(path).now() - start).total_seconds(), 30)

    def test_each_get_advances_clock_by_a_tenth(self):
        path = manifest(self.dir, {"https://example.com/a": {"status": 200, "headers": {}, "body_text": "x"}})
        transport = FixtureTransport(path)
        clock = VirtualClock(path)
        before = clock.now()
        self.get(transport, "https://example.com/a")
        self.assertAlmostEqual((clock.now() - before).total_seconds(), 0.1)

    def test_fetcher_runs_on_fixtures_and_reports_fixture_transport(self):
        path = manifest(self.dir, {
            "https://example.com/robots.txt": {"status": 404, "headers": {}, "body_text": ""},
            "https://example.com/p": {"status": 200, "headers": {"content-type": "text/plain"}, "body_text": "ok"}})
        store = {}
        hosts = type("H", (), {"get": lambda s, h: store.get(h), "put": lambda s, h, r: store.__setitem__(h, r)})()
        fetcher = Fetcher(catalog(), FixtureTransport(path), VirtualClock(path), hosts)
        outcome = fetcher.fetch(helpers.page("https://example.com/p"))
        self.assertEqual((outcome.record["transport"], outcome.text, outcome.record["reason"]), ("fixture", "ok", None))


if __name__ == "__main__":
    unittest.main()

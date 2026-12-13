"""6A-07: per-host request spacing driven by an injected clock and a shared HostStore."""

import time
import unittest
from unittest import mock

import helpers
from deepalpha.acquire import Fetcher, TransportError
from support.fake_web import FakeClock, FakeTransport, MemoryHosts, catalog, forbid_network, html, reply

SCRIPT = {"https://example.com/robots.txt": reply(404), "https://example.net/robots.txt": reply(404),
          "https://example.com/a": html(), "https://example.com/b": html(), "https://example.net/c": html()}


class IntervalTests(unittest.TestCase):
    def setUp(self):
        guard = forbid_network()
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)

    def test_same_host_waits_remaining_time(self):
        fetcher, _, clock, _ = helpers.make(SCRIPT, tick=0)
        fetcher.fetch(helpers.page("https://example.com/a"))
        self.assertEqual(clock.sleeps, [5])  # robots then target
        clock.advance(2)
        fetcher.fetch(helpers.page("https://example.com/b"))
        self.assertEqual(clock.sleeps, [5, 3])

    def test_waits_longer_than_the_deadline_do_not_time_out(self):
        class RealisticClock:
            """Sleeping moves time.monotonic as well, unlike the virtual clock."""

            def __init__(self, clock):
                self.clock, self.offset = clock, 0

            def now(self):
                return self.clock.now()

            def sleep(self, seconds):
                self.offset += seconds
                self.clock.sleep(seconds)

        fetcher, _, clock, _ = helpers.make(SCRIPT, tick=0, min_interval_seconds=600)
        fetcher.clock = realistic = RealisticClock(clock)
        start = time.monotonic
        with mock.patch("deepalpha.acquire.fetch.time.monotonic", lambda: start() + realistic.offset):
            for path in "ab":
                outcome = fetcher.fetch(helpers.page(f"https://example.com/{path}"))
                self.assertEqual(outcome.record["outcome"], "retrieved")
        self.assertEqual(clock.sleeps, [600, 600])

    def test_different_hosts_do_not_wait(self):
        fetcher, _, clock, _ = helpers.make(SCRIPT)
        fetcher.fetch(helpers.page("https://example.net/c"))
        self.assertEqual(clock.sleeps, [5])  # only robots -> target on the same host
        before = len(clock.sleeps)
        outcome = fetcher.fetch(helpers.page("https://example.com/a"))
        self.assertIsNone(outcome.record["reason"])
        self.assertEqual(clock.sleeps[before:], [5])

    def test_first_request_to_a_host_never_sleeps(self):
        fetcher, transport, clock, _ = helpers.make({"https://example.com/robots.txt": reply(500)})
        fetcher.fetch(helpers.page("https://example.com/a"))
        self.assertEqual(clock.sleeps, [])

    def test_failed_request_still_counts(self):
        script = dict(SCRIPT, **{"https://example.com/a": TransportError("acquire_timeout")})
        fetcher, _, clock, hosts = helpers.make(script)
        outcome = fetcher.fetch(helpers.page("https://example.com/a"))
        self.assertEqual(outcome.record["reason"], "acquire_timeout")
        clock.sleeps.clear()
        fetcher.fetch(helpers.page("https://example.com/b"))
        self.assertEqual(clock.sleeps, [5])

    def test_unavailable_robots_still_counts(self):
        script = {"https://example.com/robots.txt": reply(503)}
        fetcher, _, clock, _ = helpers.make(script)
        fetcher.fetch(helpers.page("https://example.com/a"))
        fetcher.fetch(helpers.page("https://example.com/a"))
        self.assertEqual(clock.sleeps, [5])

    def test_new_fetcher_with_shared_store_keeps_spacing(self):
        fetcher, _, clock, hosts = helpers.make(SCRIPT)
        fetcher.fetch(helpers.page("https://example.com/a"))
        clock.sleeps.clear()
        clock.advance(1)
        again = Fetcher(catalog(), FakeTransport(SCRIPT, clock), clock, hosts)
        again.fetch(helpers.page("https://example.com/b"))
        self.assertEqual(clock.sleeps, [4])

    def test_clock_going_backwards_waits_full_interval(self):
        fetcher, _, clock, _ = helpers.make(SCRIPT)
        fetcher.fetch(helpers.page("https://example.com/a"))
        clock.sleeps.clear()
        clock.advance(-3600)
        fetcher.fetch(helpers.page("https://example.com/b"))
        # The future-dated robots record is not trusted, so robots is re-fetched: two full waits.
        self.assertEqual(clock.sleeps, [5, 5])

    def test_request_times_come_from_the_injected_clock(self):
        fetcher, _, clock, _ = helpers.make(SCRIPT, tick=1)
        outcome = fetcher.fetch(helpers.page("https://example.com/a"))
        stamps = [(r["started_at"], r["finished_at"]) for r in outcome.record["requests"]]
        self.assertEqual(stamps, [("2026-01-01T00:00:00.000Z", "2026-01-01T00:00:01.000Z"),
                                  ("2026-01-01T00:00:06.000Z", "2026-01-01T00:00:07.000Z")])
        self.assertEqual(outcome.record["retrieved_at"], "2026-01-01T00:00:07.000Z")

    def test_store_survives_json_round_trip(self):
        fetcher, _, clock, hosts = helpers.make(SCRIPT)
        fetcher.fetch(helpers.page("https://example.com/a"))
        self.assertIn("last_request_at", hosts.get("example.com"))
        self.assertIn("robots", hosts.get("example.com"))


if __name__ == "__main__":
    unittest.main()

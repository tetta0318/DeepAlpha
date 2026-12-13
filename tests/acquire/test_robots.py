"""6A-04: robots.txt interpretation (RFC 9309 longest match) and caching, via Fetcher."""

import gzip
import unittest

import helpers
from deepalpha.acquire import TransportError, check_url
from deepalpha.acquire.robots import allows, parse_rules
from support.fake_web import MemoryHosts, forbid_network, html, reply

ROBOTS = "https://example.com/robots.txt"
BASE = "https://example.com"


class RobotsTests(unittest.TestCase):
    def setUp(self):
        guard = forbid_network()
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)

    def run_fetch(self, robots, path="/p", **kw):
        script = {ROBOTS: robots, BASE + path: html()}
        fetcher, transport, clock, hosts = helpers.make(script, **kw)
        outcome = fetcher.fetch(helpers.page(BASE + path))
        return outcome, transport, clock, hosts

    def target_calls(self, transport):
        return [u for u in transport.urls() if not u.endswith("robots.txt")]

    def assert_denied(self, text, path):
        outcome, transport, *_ = self.run_fetch(reply(200, text), path)
        self.assertEqual(outcome.record["reason"], "acquire_robots_disallowed")
        self.assertEqual(self.target_calls(transport), [])

    def assert_allowed(self, text, path, agent_text=None):
        outcome, transport, *_ = self.run_fetch(reply(200, text), path)
        self.assertIsNone(outcome.record["reason"], text)
        self.assertEqual(len(self.target_calls(transport)), 1)

    def test_disallow_line(self):
        self.assert_denied("User-agent: *\nDisallow: /p", "/p")

    def test_404_allows_everything(self):
        outcome, *_ = self.run_fetch(reply(404))
        self.assertEqual(outcome.record["outcome"], "retrieved")

    def test_unavailable_robots_is_transient_and_not_stored(self):
        for robots in (reply(429), reply(500), reply(503), TransportError("acquire_timeout"),
                       reply(301, headers={"location": "https://example.org/robots.txt"}),
                       reply(302), TransportError("acquire_connection_error")):
            with self.subTest(robots=robots):
                outcome, transport, _, hosts = self.run_fetch(robots)
                self.assertEqual(outcome.record["reason"], "acquire_robots_unavailable")
                self.assertTrue(outcome.record["transient"])
                self.assertEqual(self.target_calls(transport), [])
                self.assertNotIn("robots", hosts.get("example.com") or {})

    def test_longest_match_allow_beats_shorter_disallow_and_vice_versa(self):
        self.assert_denied("User-agent: *\nAllow: /\nDisallow: /private", "/private/a")
        self.assert_allowed("User-agent: *\nDisallow: /\nAllow: /public$", "/public")
        self.assert_denied("User-agent: *\nDisallow: /\nAllow: /public$", "/public/x")
        self.assert_allowed("User-agent: *\nDisallow: /private\nAllow: /private/open", "/private/open/x")

    def test_wildcards(self):
        self.assert_denied("User-agent: *\nDisallow: /a*c", "/abxc")
        self.assert_allowed("User-agent: *\nDisallow: /a*c", "/abx")
        self.assert_denied("User-agent: *\nDisallow: /*.pdf$", "/f/x.pdf")
        self.assert_allowed("User-agent: *\nDisallow: /*.pdf$", "/f/x.pdf.html")

    def test_equal_length_allow_wins(self):
        self.assert_allowed("User-agent: *\nDisallow: /page\nAllow: /page", "/page")
        self.assert_allowed("User-agent: *\nAllow: /page\nDisallow: /page", "/page")

    def test_empty_disallow_is_ignored_and_percent_case_is_folded(self):
        self.assert_allowed("User-agent: *\nDisallow:", "/p")
        self.assert_denied("User-agent: *\nDisallow: /a%2fb", "/a%2Fb")

    def test_other_agent_group_only_does_not_apply(self):
        self.assert_allowed("User-agent: otherbot\nDisallow: /", "/p")

    def test_own_group_wins_over_star(self):
        self.assert_allowed("User-agent: *\nDisallow: /\n\nUser-agent: DeepAlpha\nAllow: /", "/p")
        self.assert_denied("User-agent: *\nAllow: /\n\nUser-agent: deepalpha\nDisallow: /", "/p")

    def test_gzip_robots(self):
        robots = reply(200, gzip.compress(b"User-agent: *\nDisallow: /p"), {"content-encoding": "gzip"})
        outcome, transport, *_ = self.run_fetch(robots)
        self.assertEqual(outcome.record["reason"], "acquire_robots_disallowed")
        self.assertEqual(self.target_calls(transport), [])

    def test_only_first_512k_of_robots_is_read(self):
        text = "User-agent: *\n" + "# pad\n" * 100000 + "Disallow: /p\n"
        self.assert_allowed(text, "/p")

    def test_crawl_delay_sets_interval_and_over_60_is_disallowed(self):
        outcome, _, clock, _ = self.run_fetch(reply(200, "User-agent: *\nCrawl-delay: 10"))
        self.assertIsNone(outcome.record["reason"])
        self.assertGreaterEqual(max(clock.sleeps), 10)
        self.assert_denied("User-agent: *\nCrawl-delay: 120", "/p")
        self.assert_allowed("User-agent: *\nCrawl-delay: soon", "/p")

    def test_robots_cache_24_hours(self):
        script = {ROBOTS: reply(404), BASE + "/p": html(), BASE + "/q": html()}
        fetcher, transport, clock, _ = helpers.make(script)
        fetcher.fetch(helpers.page(BASE + "/p"))
        clock.advance(3600)
        fetcher.fetch(helpers.page(BASE + "/q"))
        self.assertEqual(transport.urls().count(ROBOTS), 1)
        clock.advance(25 * 3600)
        fetcher.fetch(helpers.page(BASE + "/p"))
        self.assertEqual(transport.urls().count(ROBOTS), 2)

    def test_robots_redirects_within_source_are_followed_up_to_five(self):
        def chain(count):
            script = {ROBOTS: reply(301, headers={"location": "/r1"}), BASE + "/p": html()}
            for i in range(1, count + 1):
                script[f"{BASE}/r{i}"] = reply(301, headers={"location": f"/r{i + 1}"})
            script[f"{BASE}/r{count + 1}"] = reply(200, "User-agent: *\nDisallow: /p")
            return helpers.make(script)[0].fetch(helpers.page(BASE + "/p")).record["reason"]
        self.assertEqual(chain(3), "acquire_robots_disallowed")
        self.assertEqual(chain(6), "acquire_robots_unavailable")

    def test_robots_txt_itself_is_always_allowed(self):
        policy = parse_rules(b"User-agent: *\nDisallow: /", "DeepAlpha/1")
        self.assertTrue(allows(policy, "https://example.com/robots.txt"))
        self.assertFalse(allows(policy, "https://example.com/x"))

    def test_robots_request_obeys_header_rules_and_size_cap(self):
        _, transport, *_ = self.run_fetch(reply(404))
        url, headers, limit = transport.calls[0]
        self.assertEqual((url, limit), (ROBOTS, 1048576))
        self.assertEqual(set(headers), {"User-Agent", "Accept", "Accept-Language", "Accept-Encoding", "Connection"})

    def test_check_url_decisions(self):
        def check(robots, url):
            fetcher, transport, *_ = helpers.make({ROBOTS: robots})
            return check_url(fetcher, url), transport
        result, transport = check(reply(200, "User-agent: *\nDisallow: /p"), BASE + "/p")
        self.assertEqual((result["decision"], result["reason"], result["source"]),
                         ("disallowed", "acquire_robots_disallowed", "reports"))
        result, transport = check(reply(404), BASE + "/p")
        self.assertEqual((result["decision"], result["reason"]), ("allowed", None))
        self.assertEqual(transport.urls(), [ROBOTS])
        self.assertEqual(check(reply(503), BASE + "/p")[0]["decision"], "unavailable")
        result, transport = check(reply(404), "https://evil.test/p")
        self.assertEqual((result["decision"], result["source"]), ("outside", None))
        self.assertEqual(transport.calls, [])
        self.assertEqual(check(reply(404), "ftp://example.com/")[0]["decision"], "outside")


if __name__ == "__main__":
    unittest.main()

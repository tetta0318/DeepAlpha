"""6A-05: Fetcher outcomes, redirects (each hop re-checked) and bounded decompression."""

import gzip
import unittest
import zlib
from unittest import mock

import helpers
from deepalpha.acquire import TRANSIENT_CODES, TransportError
from support.fake_web import catalog, forbid_network, html, reply

B = "https://example.com"
ROBOTS = B + "/robots.txt"
GET = B + "/p"


def go(script, url=GET, **kw):
    script = {ROBOTS: reply(404), **script}
    fetcher, transport, clock, hosts = helpers.make(script, **kw)
    request = url if isinstance(url, dict) else helpers.page(url)
    return fetcher.fetch(request), transport


class FetchTests(unittest.TestCase):
    def setUp(self):
        guard = forbid_network()
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)

    def reason(self, response, **kw):
        outcome, _ = go({GET: response}, **kw)
        return outcome.record["reason"], outcome.record["transient"]

    def test_success_records_everything(self):
        outcome, transport = go({GET: html("<h1>T</h1><p>Body</p>")})
        record = outcome.record
        self.assertEqual((record["outcome"], record["reason"], record["http_status"]), ("retrieved", None, 200))
        self.assertEqual((record["final_url"], record["material_kind"], record["transport"]), (GET, "page", "https"))
        self.assertEqual(outcome.text, "# T\n\nBody\n")
        self.assertEqual([r["purpose"] for r in record["requests"]], ["robots", "target"])
        self.assertTrue(record["requests"][0]["started_at"].endswith("Z"))
        self.assertIsNotNone(outcome.body)

    def test_request_headers_carry_no_credentials(self):
        _, transport = go({GET: html()})
        for _, headers, _ in transport.calls:
            self.assertEqual(headers, {
                "User-Agent": "DeepAlpha/1", "Accept-Language": "ja,en;q=0.8", "Accept-Encoding": "gzip",
                "Connection": "close", "Accept": "text/html,application/xhtml+xml,text/plain,text/markdown,"
                                                  "text/csv,application/json,application/pdf"})

    def test_status_table(self):
        table = {401: "acquire_access_denied", 403: "acquire_access_denied", 407: "acquire_access_denied",
                 404: "acquire_not_found", 410: "acquire_not_found", 429: "acquire_rate_limited",
                 503: "acquire_server_error", 500: "acquire_server_error", 418: "acquire_http_status",
                 204: "acquire_http_status", 302: "acquire_http_status"}
        for status, code in table.items():
            with self.subTest(status=status):
                self.assertEqual(self.reason(reply(status)), (code, code in TRANSIENT_CODES))
        self.assertTrue(self.reason(reply(503))[1])
        self.assertFalse(self.reason(reply(404))[1])

    def test_transport_errors(self):
        for code in ("acquire_timeout", "acquire_connection_error", "acquire_tls_error",
                     "acquire_protocol_error", "acquire_blocked_address"):
            with self.subTest(code=code):
                self.assertEqual(self.reason(TransportError(code)), (code, code in TRANSIENT_CODES))
        self.assertEqual(TRANSIENT_CODES, {"acquire_robots_unavailable", "acquire_timeout",
                                           "acquire_connection_error", "acquire_rate_limited",
                                           "acquire_server_error"})

    def test_oversize_discards_partial_body(self):
        outcome, _ = go({GET: html(oversize=True)})
        self.assertEqual(outcome.record["reason"], "acquire_too_large")
        self.assertIsNone(outcome.body)

    def test_max_bytes_is_passed_to_transport(self):
        _, transport = go({GET: html()}, max_bytes=2048)
        self.assertEqual([c[2] for c in transport.calls], [1048576, 2048])

    def test_gzip_bomb_stops_while_streaming(self):
        bomb = gzip.compress(b"\0" * 20_000_000)
        self.assertLess(len(bomb), 50_000)
        produced = []
        real = zlib.decompressobj

        def spy(*args):
            inner, total = real(*args), [0]
            produced.append(total)

            class Spy:
                def decompress(self, data, max_length=0):
                    self.last = max_length
                    out = inner.decompress(data, max_length)
                    assert max_length > 0, "unbounded decompress"
                    total[0] += len(out)
                    return out
                def __getattr__(self, name):
                    return getattr(inner, name)
            return Spy()
        with mock.patch("zlib.decompressobj", spy):
            outcome, _ = go({GET: reply(200, bomb, {"content-type": "text/plain", "content-encoding": "gzip"})},
                            max_bytes=100000)
        self.assertEqual(outcome.record["reason"], "acquire_too_large")
        self.assertLessEqual(max(t[0] for t in produced), 100001)

    def test_gzip_variants(self):
        headers = {"content-type": "text/plain", "content-encoding": "gzip"}
        ok = go({GET: reply(200, gzip.compress(b"hi there"), headers)})[0]
        self.assertEqual(ok.text, "hi there")
        data = gzip.compress(b"some text here")
        for body in (b"not gzip at all", data[:-6], data + b"junk"):
            with self.subTest(body=body[:6]):
                self.assertEqual(go({GET: reply(200, body, headers)})[0].record["reason"], "acquire_decode_failed")
        brotli = go({GET: reply(200, b"x", {"content-type": "text/plain", "content-encoding": "br"})})[0]
        self.assertEqual(brotli.record["reason"], "acquire_type_unsupported")
        identity = go({GET: reply(200, b"ok", {"content-type": "text/plain", "content-encoding": "identity"})})[0]
        self.assertEqual(identity.text, "ok")

    def test_types(self):
        for headers in ({"content-type": "image/png"}, {}):
            self.assertEqual(self.reason(reply(200, b"x", headers))[0], "acquire_type_unsupported")
        self.assertEqual(self.reason(html('<form><INPUT TYPE="Password"></form>'))[0], "acquire_login_required")
        self.assertEqual(self.reason(html("<p>  </p><script>x</script>"))[0], "acquire_empty")
        self.assertEqual(self.reason(reply(200, b"  \n", {"content-type": "text/plain"}))[0], "acquire_empty")

    def redirect_script(self, location, status=301):
        return {GET: reply(status, headers={"location": location}), B + "/q": html("<p>moved</p>")}

    def test_allowed_redirect_is_recorded(self):
        for location in ("/q", B + "/q", "q"):
            with self.subTest(location=location):
                outcome, transport = go(self.redirect_script(location))
                record = outcome.record
                self.assertEqual((record["reason"], record["final_url"]), (None, B + "/q"))
                self.assertEqual(record["redirects"], [{"url": GET, "status": 301}])
                self.assertEqual([r["url"] for r in record["requests"]], [ROBOTS, GET, B + "/q"])
                self.assertEqual(record["requested_url"], GET)

    def test_blocked_redirects_never_contact_the_target(self):
        for location in ("https://example.org/x", "https://evil.test/x", "http://example.com/q",
                         B + "/search?q=a", B + "/q?token=abc", "javascript:alert(1)",
                         "https://127.0.0.1/", "https://example.com:8443/q", "https://user:pw@example.com/q"):
            with self.subTest(location=location):
                outcome, transport = go(self.redirect_script(location))
                self.assertEqual(outcome.record["reason"], "acquire_redirect_blocked")
                self.assertEqual(transport.urls(), [ROBOTS, GET])

    def test_search_endpoint_redirect_allowed_for_search_requests(self):
        request = {"type": "search", "source": "reports", "query": "a b"}
        from deepalpha.research import resolve_request
        resolved = resolve_request(request, catalog())
        script = {resolved["url"]: reply(302, headers={"location": B + "/search?q=other"}),
                  B + "/search?q=other": html("<p>r</p>")}
        outcome, _ = go(script, url=resolved)
        self.assertEqual((outcome.record["reason"], outcome.record["material_kind"]), (None, "search"))

    def test_redirect_limit(self):
        def chain(hops):
            script = {GET: reply(301, headers={"location": "/r1"})}
            for i in range(1, hops):
                script[f"{B}/r{i}"] = reply(301, headers={"location": f"/r{i + 1}"})
            script[f"{B}/r{hops}"] = html("<p>end</p>")
            return go(script)[0].record["reason"]
        self.assertIsNone(chain(5))
        self.assertEqual(chain(6), "acquire_redirect_limit")

    def test_redirect_without_location(self):
        self.assertEqual(self.reason(reply(302))[0], "acquire_http_status")

    def test_every_hop_repeats_robots_check(self):
        script = {GET: reply(301, headers={"location": "https://example.net/z"}),
                  "https://example.net/robots.txt": reply(200, "User-agent: *\nDisallow: /z"),
                  "https://example.net/z": html()}
        outcome, transport = go(script)
        self.assertEqual(outcome.record["reason"], "acquire_robots_disallowed")
        self.assertNotIn("https://example.net/z", transport.urls())
        self.assertIn("https://example.net/robots.txt", transport.urls())

    def test_requests_failing_pre_checks_never_reach_transport(self):
        bad = [{"type": "page", "source": "reports", "url": "https://example.org/x"},
               {"type": "page", "source": "reports", "url": "https://EXAMPLE.com/x"},
               {"type": "page", "source": "reports", "url": B + "/x?token=1"},
               {"type": "page", "source": "reports", "url": B + "/search?q=x"},
               {"type": "page", "source": "nope", "url": B + "/x"},
               {"type": "page", "source": "other", "url": B + "/x"},
               {"type": "page", "source": "reports", "url": "http://example.com/x"},
               {"type": "page", "source": "reports", "url": B + "/x", "extra": 1}]
        for request in bad:
            with self.subTest(request=request):
                outcome, transport = go({}, url=request)
                self.assertEqual(outcome.record["reason"], "acquire_request_invalid")
                self.assertFalse(outcome.record["transient"])
                self.assertEqual(transport.calls, [])

    def test_deadline_is_three_timeouts_from_start(self):
        seen = []
        fetcher, transport, *_ = helpers.make({ROBOTS: reply(404), GET: html()}, timeout_seconds=7)
        original = transport.get
        import time
        before = time.monotonic()

        def spy(url, headers, *, timeout, deadline, max_bytes):
            seen.append((timeout, deadline))
            return original(url, headers, timeout=timeout, deadline=deadline, max_bytes=max_bytes)
        transport.get = spy
        fetcher.fetch(helpers.page(GET))
        self.assertEqual({t for t, _ in seen}, {7})
        self.assertAlmostEqual(seen[0][1], seen[-1][1], delta=0.1)  # one deadline for the whole fetch
        self.assertAlmostEqual(seen[0][1] - before, 21, delta=1)


if __name__ == "__main__":
    unittest.main()

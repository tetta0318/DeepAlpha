"""Exercise source catalog validation and URL policy through the public research API."""

from copy import deepcopy
import json
from pathlib import Path
import unittest

from deepalpha.research import (
    CatalogError, SourceRequestError, is_search_endpoint, match_source, normalize_url,
    parse_catalog, resolve_request,
)


def catalog_data():
    entry = {
        "id": "reports", "description": "Reports", "domains": ["example.com"],
        "search": "https://example.com/search?q={query}&lang=ja", "seeds": ["https://example.com/"],
        "terms": "Reviewed 2026-01-01", "min_interval_seconds": 1.5,
    }
    return {
        "catalog_version": 1, "user_agent": "DeepAlpha/1", "pdf_command": ["pdf", "{input}"],
        "entries": [entry, dict(entry, id="other", domains=["example.org"], search=None, seeds=[])],
    }


def parse(data):
    return parse_catalog(json.dumps(data).encode())


class CatalogTests(unittest.TestCase):
    def test_defaults_overrides_and_example(self):
        data = catalog_data()
        limits = {"timeout_seconds": 60, "max_bytes": 1024, "max_text_chars": 200000}
        data["entries"][1].update(limits)
        first, second = parse(data)["entries"]
        for key, default in zip(limits, [20, 5242880, 50000]):
            self.assertEqual(first[key], default)
            self.assertEqual(second[key], limits[key])
        example = Path(__file__).resolve().parents[2] / "config/sources.example.json"
        self.assertTrue(parse_catalog(example.read_bytes())["entries"])

    def test_strict_json_and_duplicate_keys(self):
        for raw in [b'\xff', b'{}!', b'{"broken":}', b'{}\x00', b'\xef\xbb\xbf{}', b'[]', '{}']:
            with self.subTest(raw=raw), self.assertRaises(CatalogError):
                parse_catalog(raw)
        for raw in [b'{"entries":[],"entries":[]}', b'{"entries":[{"id":1,"id":2}]}']:
            with self.subTest(raw=raw), self.assertRaisesRegex(CatalogError, "entries|id"):
                parse_catalog(raw)
        for constant in ["NaN", "Infinity", "-Infinity", "1e1000"]:
            raw = json.dumps(catalog_data()).replace("1.5", constant).encode()
            with self.subTest(constant=constant), self.assertRaisesRegex(CatalogError, "min_interval_seconds"):
                parse_catalog(raw)

    def test_catalog_fields(self):
        invalid = {
            "catalog_version": [True, 1.0, 2], "unknown": [None], "entries": [[], [None] * 51],
            "pdf_command": ["cmd", [], ["cmd"], ["{input}"] * 2, [1, "{input}"], ["x"] * 10 + ["{input}"]],
            "user_agent": ["", "日本語", "/1", "Agent1/1", "Agent/\n", "x" * 201],
        }
        for key, values in invalid.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaisesRegex(CatalogError, key):
                    parse(dict(catalog_data(), **{key: value}))

    def test_missing_fields(self):
        for level in ("catalog", "entry"):
            data = catalog_data()
            obj = data if level == "catalog" else data["entries"][0]
            for key in list(obj):
                previous = obj.pop(key)
                with self.subTest(key=key), self.assertRaisesRegex(CatalogError, key):
                    parse(data)
                obj[key] = previous

    def test_entry_fields(self):
        base = "https://example.com/"
        invalid = {
            "id": ["A", "-a", "other", "z" * 33], "unknown": [42],
            "description": ["", "a\nb", "end\n", "x" * 201],
            "domains": [[], ["127.0.0.1"], ["[::1]"], ["example.com:443"], ["Example.com"],
                        ["*.example.com"], ["example.com.urL"], ["example.com", "example.com"],
                        ["sub.example.com", "example.com"], ["example.org"], ["www.example.org"],
                        ["-bad.com"], ["é.com"], ["a.com"] * 11],
            "search": [base + suffix for suffix in (
                "s?q=x", "s?q={query}&x={query}", "{query}?q=x", "s?q=a{query}", "s?q={query}a",
                "s?q=a={query}", "s?Token={query}", "s?q={query}#f",
            )] + ["https://else.org/s?q={query}", "https://EXAMPLE.com/s?q={query}"],
            "seeds": [["https://else.org/"], ["https://example.com"], [base + "search?other=1"],
                      [base] * 11],
            "terms": ["", "z" * 501], "min_interval_seconds": [0, True, 3601],
            "timeout_seconds": [61, False], "max_text_chars": [999, 200001, 2000.0],
            "max_bytes": [1023, 20971521, 2048.0],
        }
        for key, values in invalid.items():
            for value in values:
                data = catalog_data()
                if key == "domains":
                    data["entries"][0].update(search=None, seeds=[])
                data["entries"][0][key] = value
                with self.subTest(key=key, value=value), self.assertRaisesRegex(CatalogError, key):
                    parse(data)


class RequestTests(unittest.TestCase):
    def setUp(self):
        self.catalog = parse(catalog_data())

    def test_canonical_url(self):
        cases = {
            "HTTPS://EXAMPLE.com:443#f": "https://example.com/",
            "https://例え.jp/猫?名=値": "https://xn--r8jz45g.jp/%E7%8C%AB?%E5%90%8D=%E5%80%A4",
            "https://example.com?code=7203": "https://example.com/?code=7203",
            "https://example.com/a%2Fb?q=%40": "https://example.com/a%2Fb?q=%40",
            "https://example.com/" + "a" * 2028: "https://example.com/" + "a" * 2028,
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_url(raw), expected)
                self.assertEqual(normalize_url(expected), expected)

    def test_rejected_urls(self):
        hosts = ["127.0.0.1", "[::1]", "localhost", "2130706433", "0x7f000001",
                 "0177.0.0.1", "0x7f.0x0.0x0.0x1", "127.1", "example.com.", "example.com:",
                 "example.com:8443", "example.com:0443", "bad@example.com", "example.com@evil.org",
                 "example.com%40evil.org", "evil.org%2F.example.com", "evil.org%5c.example.com",
                 "evil.org%3A443.example.com", "evil.org\\.example.com", "evil.org／.example.com"]
        urls = ["https://" + host + "/" for host in hosts]
        urls += ["http://example.com", "https://example.com/" + "x" * 2029,
                 "https://exa\tmple.com", "https://example.com/p\x00", " https://example.com/",
                 "https://example.com/\\x", "https://example.com/a b", None]
        for url in urls:
            with self.subTest(url=url), self.assertRaises(SourceRequestError):
                normalize_url(url)

    def test_secret_argument_names(self):
        names = ("access_token api_key apikey auth authorization password passwd pwd secret session "
                 "sessionid signature sig Token x-amz-credential x-amz-security-token X-Amz-Signature "
                 "x-goog-credential x-goog-signature %74ok%65n").split()
        for name in names:
            with self.subTest(name=name), self.assertRaises(SourceRequestError):
                normalize_url("https://example.com/?q=y&" + name + "=private")

    def test_domains_and_search_endpoints(self):
        for host, expected in [("example.com", "reports"), ("www.example.com", "reports"),
                               ("badexample.com", None), ("example.com.evil.org", None),
                               ("é.example.com", "reports"), ("ｅvil.org", None)]:
            with self.subTest(host=host):
                self.assertEqual(match_source("https://" + host, self.catalog), expected)
        for suffix, expected in [("search?lang=ja&q=y", True), ("search", True), ("search/x", False)]:
            self.assertEqual(is_search_endpoint("https://example.com/" + suffix, self.catalog), expected)
        self.assertFalse(is_search_endpoint("https://www.example.com/search", self.catalog))

    def test_resolve_page_and_search(self):
        page = {"type": "page", "source": "reports", "url": "https://WWW.example.com:443#s"}
        search = {"type": "search", "source": "reports", "query": "  /@ &猫  "}
        before = deepcopy(search)
        self.assertEqual(resolve_request(page, self.catalog), dict(page, url="https://www.example.com/"))
        self.assertEqual(resolve_request(search, self.catalog), dict(
            search, query="/@ &猫", url="https://example.com/search?q=%2F%40%20%26%E7%8C%AB&lang=ja"))
        self.assertEqual(search, before)
        self.assertEqual(resolve_request(dict(search, query="a" * 200), self.catalog)["query"], "a" * 200)

    def test_invalid_requests(self):
        page = {"type": "page", "source": "reports", "url": "https://example.com/"}
        search = {"type": "search", "source": "reports", "query": "x"}
        requests = [None, {}, dict(page, type="other"), dict(page, source="unknown"),
                    dict(page, url="https://example.org/"), dict(page, url="http://example.com"),
                    dict(page, url="https://example.com/search?other=0"), dict(search, source="other"),
                    dict(search, source="unknown"), dict(search, url="https://example.com/search"),
                    dict(page, query=""), dict(search, query="😀" * 200)]
        for valid in (page, search):
            requests.extend({k: v for k, v in valid.items() if k != missing} for missing in valid)
        requests.extend(dict(search, query=q) for q in ("", "   ", "a" * 201, "a\nb", "\nx", None))
        for request in requests:
            with self.subTest(request=request), self.assertRaises(SourceRequestError):
                resolve_request(request, self.catalog)

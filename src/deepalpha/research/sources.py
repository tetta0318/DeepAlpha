"""Validate source catalogs and resolve page and search requests without I/O.
Public functions accept catalog data, URLs, or requests and use only the standard library.
"""

import ipaddress
import json
import re
import unicodedata
from urllib.parse import quote, unquote, urlsplit

_DEFAULTS = {"timeout_seconds": 20, "max_bytes": 5242880, "max_text_chars": 50000}
_ENTRY_KEYS = {"id", "description", "domains", "search", "seeds", "terms", "min_interval_seconds"}
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_IPV4_PART = re.compile(r"(?:[0-9]+|0x[0-9a-f]+)")
_SECRET = set("""
access_token api_key apikey auth authorization password passwd pwd secret session sessionid
signature sig token x-amz-credential x-amz-security-token x-amz-signature
x-goog-credential x-goog-signature
""".split())
_URI_SAFE = ":/?#[]@!$&'()*+,;=%"


class CatalogError(ValueError):
    """The catalog violates the schema."""


class SourceRequestError(ValueError):
    """The URL or request violates source policy."""


def _control(text):
    return any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in text)


def _hostname(host):
    labels = host.split(".")
    if len(labels) < 2 or len(host) > 253 or not all(_LABEL.fullmatch(s) for s in labels):
        return False
    if all(_IPV4_PART.fullmatch(s) for s in labels):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return True
    return False


def normalize_url(url: str) -> str:
    """Return a canonical HTTPS URL, rejecting unsafe authorities and secret arguments."""
    if (not isinstance(url, str) or len(url) > 2048 or _control(url)
            or any(c.isspace() for c in url) or "\\" in url):
        raise SourceRequestError("Invalid URL text.")
    try:
        parts = urlsplit(url)
        host, colon, port = parts.netloc.partition(":")
        if (parts.scheme != "https" or "@" in parts.netloc or (colon and port != "443")
                or not host or "%" in host):
            raise SourceRequestError("Invalid URL authority.")
        host = host.lower().encode("idna").decode("ascii")
        if not _hostname(host):
            raise SourceRequestError("Invalid URL host.")
        for argument in re.split(r"[&;]", parts.query):
            if unquote(argument.partition("=")[0]).lower() in _SECRET:
                raise SourceRequestError("Secret query argument.")
        path = quote(parts.path or "/", safe=_URI_SAFE)
        query = quote(parts.query, safe=_URI_SAFE)
    except SourceRequestError:
        raise
    except ValueError:
        raise SourceRequestError("Malformed URL.") from None
    result = f"https://{host}{path}"
    if query:
        result += "?" + query
    if len(result) > 2048:
        raise SourceRequestError("Canonical URL exceeds length limit.")
    return result


def _belongs(host, domain):
    return host == domain or host.endswith("." + domain)


def match_source(url: str, catalog: dict) -> str | None:
    """Return the source owning the URL's host, if present."""
    host = urlsplit(normalize_url(url)).hostname
    for entry in catalog["entries"]:
        if any(_belongs(host, d) for d in entry["domains"]):
            return entry["id"]
    return None


def _endpoint(url):
    parts = urlsplit(url)
    return parts.hostname, parts.path


def is_search_endpoint(url: str, catalog: dict) -> bool:
    """Compare the URL's canonical host and path with configured search endpoints."""
    target = _endpoint(normalize_url(url))
    return any(entry["search"] and _endpoint(entry["search"].replace("{query}", "x")) == target
               for entry in catalog["entries"])


def resolve_request(request: dict, catalog: dict) -> dict:
    """Validate a model request and return its normalized fields."""
    if not isinstance(request, dict):
        raise SourceRequestError("Expected a request object.")
    kind = request.get("type")
    if kind not in ("search", "page"):
        raise SourceRequestError("Invalid request type.")
    field = "query" if kind == "search" else "url"
    if request.keys() != {"type", "source", field}:
        raise SourceRequestError("Invalid request keys.")
    entry = next((e for e in catalog["entries"] if e["id"] == request["source"]), None)
    if entry is None:
        raise SourceRequestError("Unknown source.")
    result = dict(request)
    if kind == "search":
        query = request["query"]
        if (not entry["search"] or not isinstance(query, str) or _control(query)
                or not 1 <= len(query.strip()) <= 200):
            raise SourceRequestError("Invalid search request.")
        result["query"] = query.strip()
        url = entry["search"].replace("{query}", quote(result["query"], safe=""))
    else:
        url = request["url"]
    result["url"] = normalize_url(url)
    if match_source(result["url"], catalog) != entry["id"]:
        raise SourceRequestError("URL outside requested source.")
    if kind == "page" and is_search_endpoint(result["url"], catalog):
        raise SourceRequestError("Search endpoint requested as page.")
    return result


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise CatalogError(f"Duplicate key: {key}")
        result[key] = value
    return result


def _keys(obj, field, required, optional=()):
    if not isinstance(obj, dict):
        raise CatalogError(field)
    invalid = (required - obj.keys()) | (obj.keys() - required - set(optional))
    if invalid:
        raise CatalogError(f"{field}: {', '.join(sorted(invalid))}")


def _array(value, field, low, high):
    if not isinstance(value, list) or not low <= len(value) <= high:
        raise CatalogError(field)
    return value


def _text(value, limit):
    return isinstance(value, str) and 1 <= len(value) <= limit


def _catalog_url(url, field, domains):
    try:
        canonical = normalize_url(url)
    except SourceRequestError:
        raise CatalogError(field) from None
    if canonical != url or not any(_belongs(urlsplit(canonical).hostname, d) for d in domains):
        raise CatalogError(field)


def _entry(entry, ids, domains):
    _keys(entry, "entries", _ENTRY_KEYS, _DEFAULTS)
    source = entry["id"]
    if not _text(source, 32) or not re.fullmatch("[a-z0-9][a-z0-9-]*", source) or source in ids:
        raise CatalogError("id")
    ids.add(source)
    description = entry["description"]
    if not _text(description, 200) or description.splitlines() != [description]:
        raise CatalogError("description")
    if not _text(entry["terms"], 500):
        raise CatalogError("terms")
    for domain in _array(entry["domains"], "domains", 1, 10):
        if (not isinstance(domain, str) or not _hostname(domain)
                or not re.fullmatch("[a-z]{2,63}", domain.rsplit(".", 1)[-1])
                or any(_belongs(domain, d) or _belongs(d, domain) for d in domains)):
            raise CatalogError("domains")
        domains.add(domain)
    search = entry["search"]
    search_endpoint = None
    if search is not None:
        if not isinstance(search, str) or search.count("{query}") != 1:
            raise CatalogError("search")
        concrete = search.replace("{query}", "x")
        _catalog_url(concrete, "search", entry["domains"])
        search_endpoint = _endpoint(concrete)
        arguments = search.partition("?")[2].split("&")
        if not any(arg.partition("=")[1:] == ("=", "{query}") for arg in arguments):
            raise CatalogError("search")
    for seed in _array(entry["seeds"], "seeds", 0, 10):
        _catalog_url(seed, "seeds", entry["domains"])
        if _endpoint(seed) == search_endpoint:
            raise CatalogError("seeds")
    limits = [
        ("min_interval_seconds", (int, float), 1, 3600),
        ("timeout_seconds", (int, float), 1, 60),
        ("max_bytes", (int,), 1024, 20971520),
        ("max_text_chars", (int,), 1000, 200000),
    ]
    for key, default in _DEFAULTS.items():
        entry.setdefault(key, default)
    for key, types, low, high in limits:
        value = entry[key]
        if type(value) not in types or not low <= value <= high:
            raise CatalogError(key)


def parse_catalog(data: bytes) -> dict:
    """Parse strict UTF-8 catalog JSON and populate optional acquisition limits."""
    if not isinstance(data, bytes):
        raise CatalogError("catalog: expected UTF-8 bytes")
    try:
        # A sentinel cannot pass any schema field, preserving the offending key.
        catalog = json.loads(data.decode("utf-8"), object_pairs_hook=_object,
                             parse_constant=lambda _: object())
    except CatalogError:
        raise
    except (ValueError, RecursionError):
        raise CatalogError("catalog: invalid UTF-8 JSON") from None
    _keys(catalog, "catalog", {"catalog_version", "user_agent", "pdf_command", "entries"})
    if type(catalog["catalog_version"]) is not int or catalog["catalog_version"] != 1:
        raise CatalogError("catalog_version")
    agent = catalog["user_agent"]
    if (not _text(agent, 200) or not re.fullmatch("[ -~]+", agent)
            or not re.fullmatch("[A-Za-z_-]+", agent.partition("/")[0])):
        raise CatalogError("user_agent")
    command = catalog["pdf_command"]
    if command is not None:
        _array(command, "pdf_command", 1, 10)
        if not all(isinstance(s, str) for s in command) or command.count("{input}") != 1:
            raise CatalogError("pdf_command")
    ids, domains = set(), set()
    for entry in _array(catalog["entries"], "entries", 1, 50):
        _entry(entry, ids, domains)
    return catalog

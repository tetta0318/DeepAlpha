"""Apply catalog and robots policy to each hop and produce auditable fetch records."""
import hashlib
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol
from urllib.parse import urljoin, urlsplit

from deepalpha.research import (SourceRequestError, is_search_endpoint, match_source,
                                 normalize_url, resolve_request)

from .extract import decode_body, extract
from .fixture import FixtureTransport
from .robots import allows, parse_rules
from .transport import TransportError, request_headers

TRANSIENT_CODES = frozenset("acquire_robots_unavailable acquire_timeout acquire_connection_error acquire_rate_limited acquire_server_error".split())
REDIRECTS = {301, 302, 303, 307, 308}


class Clock(Protocol):
    def now(self) -> datetime: ...
    def sleep(self, seconds): ...


class SystemClock:
    def now(self):
        return datetime.now(timezone.utc)

    def sleep(self, seconds):
        time.sleep(seconds)


class HostStore(Protocol):
    def get(self, host) -> dict | None: ...
    def put(self, host, record): ...


@dataclass
class FetchOutcome:
    record: dict
    body: bytes | None
    text: str | None


def stamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def age(now, previous):
    return (now - datetime.fromisoformat(previous.replace("Z", "+00:00"))).total_seconds()


def status_reason(status):
    if status in (401, 403, 407):
        return "acquire_access_denied"
    if status in (404, 410):
        return "acquire_not_found"
    if status == 429:
        return "acquire_rate_limited"
    if 500 <= status <= 599:
        return "acquire_server_error"
    return "acquire_http_status"


class Fetcher:
    def __init__(self, catalog, transport, clock, hosts):
        self.catalog, self.transport = catalog, transport
        self.clock, self.hosts = clock, hosts

    def fetch(self, request):
        run = FetchRun(self, request)
        try:
            raw = dict(request)
            if raw.get("type") == "search":
                raw.pop("url", None)
            if resolve_request(raw, self.catalog) != request:
                raise TransportError("acquire_request_invalid")
            return run.fetch()
        except SourceRequestError:
            reason = "acquire_request_invalid"
        except TransportError as exc:
            reason = exc.code
        run.record.update(outcome="failed", reason=reason, transient=reason in TRANSIENT_CODES)
        return FetchOutcome(run.record, None, None)


class FetchRun:
    def __init__(self, fetcher, request):
        self.fetcher = fetcher
        self.clock = fetcher.clock
        self.hosts = fetcher.hosts
        self.catalog = fetcher.catalog
        self.url = request.get("url")
        self.source = request.get("source")
        self.kind = request.get("type")
        self.entry = next((e for e in self.catalog["entries"] if e["id"] == self.source), {})
        self.timeout = self.entry.get("timeout_seconds", 20)
        self.deadline = None  # starts with the first request; politeness waits do not consume it
        self.headers = request_headers(self.catalog["user_agent"])
        self.record = dict.fromkeys("final_url reason http_status content_type charset material_kind extractor title body_sha256 body_bytes text_sha256 text_chars robots".split())
        self.record.update(request=request, requested_url=self.url, redirects=[], requests=[],
                           transport="fixture" if isinstance(fetcher.transport, FixtureTransport) else "https",
                           retrieved_at=stamp(self.clock.now()), user_agent=self.catalog["user_agent"],
                           truncated=False, transient=False)

    def redirect(self, url, location, *, page):
        try:
            target = normalize_url(urljoin(url, location))
            if match_source(target, self.catalog) != self.source:
                raise ValueError
            if page and is_search_endpoint(target, self.catalog):
                raise ValueError
            return target
        except (ValueError, SourceRequestError):
            raise TransportError("acquire_redirect_blocked") from None

    def get(self, url, purpose, limit):
        host = urlsplit(url).hostname
        state = self.hosts.get(host) or {}
        interval = self.entry["min_interval_seconds"]
        policy = state.get("robots")
        now = self.clock.now()
        if policy and 0 <= age(now, policy["retrieved_at"]) < 86400:
            interval = max(interval, policy["delay"])
        if previous := state.get("last_request_at"):
            wait = max(0, interval - max(0, age(now, previous)))
            if wait:
                before = time.monotonic()
                self.clock.sleep(wait)
                if self.deadline is not None:
                    self.deadline += time.monotonic() - before
        if self.deadline is None:
            self.deadline = time.monotonic() + 3 * self.timeout
        if time.monotonic() >= self.deadline:
            raise TransportError("acquire_timeout")
        call = dict(url=url, purpose=purpose, started_at=stamp(self.clock.now()),
                    http_status=None, error=None)
        if purpose != "robots":
            self.record["final_url"] = url
        self.record.update(http_status=None, content_type=None)
        try:
            response = self.fetcher.transport.get(url, self.headers, timeout=self.timeout,
                                                 deadline=self.deadline, max_bytes=limit)
            call["http_status"] = response.status
            self.record.update(http_status=response.status, content_type=(response.headers.get("content-type") or "")[:200] or None)
            return response
        except TransportError as exc:
            call["error"] = exc.code
            raise
        finally:
            finished = stamp(self.clock.now())
            call["finished_at"] = self.record["retrieved_at"] = finished
            self.record["requests"].append(call)
            self.hosts.put(host, {**(self.hosts.get(host) or {}), "last_request_at": finished})

    def robots(self, target):
        host = urlsplit(target).hostname
        url = f"https://{host}/robots.txt"
        policy = (self.hosts.get(host) or {}).get("robots")
        cached = bool(policy and 0 <= age(self.clock.now(), policy["retrieved_at"]) < 86400)
        report = dict(url=url, http_status=None, decision="unavailable", cached=cached,
                      retrieved_at=stamp(self.clock.now()))
        self.record["robots"] = report
        if not cached:
            try:
                for hop in range(6):
                    report["http_status"] = None
                    response = self.get(url, "robots", 1048576)
                    status = report["http_status"] = response.status
                    if 200 <= status < 300:
                        body = decode_body(response, 1048576)
                    elif 400 <= status < 500 and status != 429:
                        body = b""
                    elif 300 <= status < 400 and hop < 5 and response.headers.get("location"):
                        url = self.redirect(url, response.headers["location"], page=self.kind == "page")
                        continue
                    else:
                        raise TransportError("acquire_robots_unavailable")
                    policy = parse_rules(body, self.catalog["user_agent"])
                    policy.update(http_status=status, retrieved_at=self.record["retrieved_at"])
                    self.hosts.put(host, {**self.hosts.get(host), "robots": policy})
                    break
            except TransportError:
                report["retrieved_at"] = self.record["retrieved_at"]
                raise TransportError("acquire_robots_unavailable") from None
        report.update(http_status=policy["http_status"], retrieved_at=policy["retrieved_at"],
                      decision="allowed" if allows(policy, target) else "disallowed")
        if report["decision"] == "disallowed":
            raise TransportError("acquire_robots_disallowed")

    def fetch(self):
        url = self.url
        limit = self.entry["max_bytes"]
        for hop in range(6):
            self.robots(url)
            response = self.get(url, "redirect" if hop else "target", limit)
            if response.status not in REDIRECTS or not response.headers.get("location"):
                break
            if hop == 5:
                raise TransportError("acquire_redirect_limit")
            target = self.redirect(url, response.headers["location"], page=self.kind == "page")
            self.record["redirects"].append({"url": url, "status": response.status})
            url = target
        if response.status != 200:
            raise TransportError(status_reason(response.status))
        body = decode_body(response, limit)
        kind, charset, title, text, truncated = extract(
            body, response.headers.get("content-type", ""), url, self.entry["max_text_chars"],
            self.catalog["pdf_command"])
        self.record.update(outcome="retrieved", charset=charset, extractor=kind, title=title,
                           material_kind=self.kind, truncated=truncated, body_bytes=len(body),
                           text_chars=len(text), body_sha256=hashlib.sha256(body).hexdigest(),
                           text_sha256=hashlib.sha256(text.encode()).hexdigest())
        return FetchOutcome(self.record, body, text)


def check_url(fetcher, url):
    result = dict(url=url, source=None, decision="outside", reason="acquire_request_invalid")
    try:
        target = normalize_url(url)
    except SourceRequestError:
        return result
    source = match_source(target, fetcher.catalog)
    result.update(url=target, source=source)
    if source is not None:
        run = FetchRun(fetcher, dict(url=target, source=source))
        try:
            run.robots(target)
            result.update(decision="allowed", reason=None)
        except TransportError as exc:
            result.update(decision=run.record["robots"]["decision"], reason=exc.code)
    return result

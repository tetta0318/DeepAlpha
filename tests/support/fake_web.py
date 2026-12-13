"""Fakes for fetcher tests: network guard, scripted transport, fake clock, host store, manifests."""

import json
import socket
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest import mock

from deepalpha.acquire import TransportError, TransportResponse
from deepalpha.research import parse_catalog

START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _refuse(*args, **kwargs):
    raise AssertionError("test touched the network")


@contextmanager
def forbid_network():
    """Fail any socket.connect or name lookup made with the real socket module."""
    with mock.patch.object(socket.socket, "connect", _refuse), \
            mock.patch.object(socket, "getaddrinfo", _refuse), \
            mock.patch.object(socket, "create_connection", _refuse):
        yield


def catalog(**limits):
    entry = {"id": "reports", "description": "Reports", "domains": ["example.com", "example.net"],
             "search": "https://example.com/search?q={query}", "seeds": ["https://example.com/"],
             "terms": "t", "min_interval_seconds": 5}
    entry.update(limits)
    other = dict(entry, id="other", domains=["example.org"], search=None, seeds=[])
    data = {"catalog_version": 1, "user_agent": "DeepAlpha/1", "pdf_command": None,
            "entries": [entry, other]}
    return parse_catalog(json.dumps(data).encode())


def reply(status=200, body=b"", headers=None, oversize=False):
    if isinstance(body, str):
        body = body.encode()
    return TransportResponse(status, {k.lower(): v for k, v in (headers or {}).items()}, body, oversize)


def html(body="<p>hello</p>", **kw):
    return reply(200, body, {"content-type": "text/html; charset=utf-8", **kw.pop("headers", {})}, **kw)


class FakeClock:
    def __init__(self):
        self.value = START
        self.sleeps = []

    def now(self):
        return self.value

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.value += timedelta(seconds=seconds)

    def advance(self, seconds):
        self.value += timedelta(seconds=seconds)


class MemoryHosts:
    def __init__(self):
        self.data = {}

    def get(self, host):
        return json.loads(json.dumps(self.data[host])) if host in self.data else None

    def put(self, host, record):
        self.data[host] = json.loads(json.dumps(record))


class FakeTransport:
    """Scripted by URL. A list is consumed one item per call (the last one repeats)."""

    def __init__(self, script=None, clock=None, tick=0):
        self.script, self.clock, self.tick = dict(script or {}), clock, tick
        self.calls = []

    def get(self, url, headers, *, timeout, deadline, max_bytes):
        self.calls.append((url, dict(headers), max_bytes))
        if self.clock and self.tick:
            self.clock.advance(self.tick)
        item = self.script.get(url)
        if isinstance(item, list):
            item = item.pop(0) if len(item) > 1 else item[0]
        if item is None:
            item = reply(404) if url.endswith("/robots.txt") else TransportError("acquire_connection_error")
        if isinstance(item, Exception):
            raise item
        return item

    def urls(self):
        return [call[0] for call in self.calls]


def manifest(directory, responses, start="2026-01-01T00:00:00Z"):
    """Write a fixture manifest and return its path."""
    path = directory / "web.json"
    path.write_text(json.dumps({"fixture_version": 1, "start": start, "responses": responses}))
    return path

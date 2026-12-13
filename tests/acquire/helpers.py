"""Shared setup for acquire tests: import path and a Fetcher factory."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deepalpha.acquire import Fetcher  # noqa: E402
from support.fake_web import FakeClock, FakeTransport, MemoryHosts, catalog  # noqa: E402


def make(script=None, tick=0, hosts=None, clock=None, **limits):
    clock = clock or FakeClock()
    transport = FakeTransport(script, clock, tick)
    hosts = hosts if hosts is not None else MemoryHosts()
    return Fetcher(catalog(**limits), transport, clock, hosts), transport, clock, hosts


def page(url):
    return {"type": "page", "source": "reports", "url": url}

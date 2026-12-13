"""Check a source catalog against robots.txt without a task: `check_catalog(data, urls)`.

Fetches robots.txt only, never a body. Host records stay in memory; nothing is written to a task.
"""

import json

from ..acquire import Fetcher, check_url
from ..research import parse_catalog
from .acquire import web_environment


class _MemoryHosts:
    def __init__(self):
        self.data = {}

    def get(self, host):
        return json.loads(json.dumps(self.data[host])) if host in self.data else None

    def put(self, host, record):
        self.data[host] = json.loads(json.dumps(record))


def check_catalog(data: bytes, urls=()) -> list[dict]:
    """Return check_url results for every seed (catalog order) and then each of ``urls``.

    An invalid catalog raises ``CatalogError`` (a ValueError).
    """
    catalog = parse_catalog(data)
    fetcher = Fetcher(catalog, *web_environment(), _MemoryHosts())
    targets = [seed for entry in catalog["entries"] for seed in entry["seeds"]] + list(urls)
    return [check_url(fetcher, url) for url in targets]

"""Shared fixed data for the research tests."""

import json
from pathlib import Path

from deepalpha.research import root_research_spec, root_thought_spec

FIXTURES = Path(__file__).resolve().parents[2] / "docs" / "fixtures"
TASK_ID = "11111111-1111-4111-8111-111111111111"
SLICE_ID = "22222222-2222-4222-8222-222222222222"
REQUEST = "夜間開館案の利点と負担を整理する。"
SOURCE_NAME = "general-research-source.md"
ATTACHMENTS = [{"name": SOURCE_NAME, "path": f"attachments/1/{SOURCE_NAME}"}]
CONDITIONS = {"effort": "standard", "format": "report", "scope": None}


def gleaner_path(path, task_id=TASK_ID, slice_id=SLICE_ID, cycle=1):
    return f"deepalpha/{task_id}/{cycle}/{slice_id}/{path}"


def thought_spec(attachments=ATTACHMENTS):
    return root_thought_spec(
        task_id=TASK_ID, slice_id=SLICE_ID, question=REQUEST, attachments=attachments)


def research_spec(attachments=ATTACHMENTS):
    return root_research_spec(
        task_id=TASK_ID, slice_id=SLICE_ID, question=REQUEST, attachments=attachments)


def path_map(spec):
    """Map task paths to Gleaner paths for every input."""
    return {item["path"]: gleaner_path(item["path"]) for item in spec["inputs"]}


def visible(spec):
    """Map Gleaner paths to task paths, as parse_decision expects."""
    return {g: t for t, g in path_map(spec).items()}


def fixture_text(name):
    return (FIXTURES / f"thought-decision-{name}.json").read_text(encoding="utf-8")


def fixture(name):
    return json.loads(fixture_text(name))


def attachments(count):
    return [{"name": f"{n}.md", "path": f"attachments/1/{n}.md"} for n in "abc"[:count]]


def catalog_v2():
    """A parsed catalog with a searchable source with seeds and a plain one."""
    from deepalpha.research import parse_catalog
    return parse_catalog(json.dumps({
        "catalog_version": 1, "user_agent": "DeepAlphaTest/1.0", "pdf_command": None,
        "entries": [
            {"id": "gov-stats", "description": "政府統計の公開ページ", "terms": "統計 人口", "min_interval_seconds": 2,
             "domains": ["stats.example.go.jp", "data.example.go.jp"],
             "search": "https://stats.example.go.jp/search?q={query}",
             "seeds": ["https://stats.example.go.jp/", "https://data.example.go.jp/top"]},
            {"id": "lib-docs", "description": "図書館の案内", "terms": "開館 時間", "min_interval_seconds": 2,
             "domains": ["lib.example.org"], "search": None, "seeds": []},
        ]}).encode("utf-8"))

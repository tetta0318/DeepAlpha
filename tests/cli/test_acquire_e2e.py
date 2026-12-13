"""End-to-end `run` on the fixture web (6B-01, 6B-02) and the `check-sources` command (6B-03).

Every case runs separate CLI processes (no real network: a sitecustomize makes any connection fail). The
fake Gleaner answers from a scripted fake model that reads only the material it received (web_model).
"""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
from support import FAKE, read
from support.fake_web import web_calls
from support.invariants import acquire_violations, violations
from support.recovery import Driver
from support.web_model import WebScenario, web_model

WEB = HERE.parent / "docs/fixtures/web"
REQUEST = "星川市立図書館の夜間開館の試行結果は？"
SRC = str(HERE.parent / "src")


def stage(tmp, name, change=None):
    """Copy the fixture web (and its catalog with the fake extractor) under tmp/name; return (web, catalog)."""
    web = Path(tmp) / name / "web"
    shutil.copytree(WEB, web)
    if change:
        page = web / "pages/night-trial.html"
        page.write_text(page.read_text().replace(*change))
    data = json.loads((web / "catalog.json").read_text())
    data["pdf_command"] = [sys.executable, str(HERE / "support/fake_pdftotext.py"), "{input}"]
    (web / "catalog.json").write_text(json.dumps(data, ensure_ascii=False))
    return web, web / "catalog.json"


def run_task(tmp, name, change=None):
    web, catalog = stage(tmp, name, change)
    root = Path(tmp) / name
    (root / "case").mkdir()
    case = WebScenario(root / "case")
    case.env = {"DEEPALPHA_WEB_FIXTURE": str(web / "responses.json"),
                "PYTHONPATH": f"{HERE / 'support/nonet'}:{SRC}"}
    case.task = case.cli("create", REQUEST).stdout.strip()
    case.directory = case.root / "data/tasks" / case.task
    case.cycle = case.directory / "cycles/1"
    driver = Driver(case, web_model(case))
    for _ in range(200):
        done = driver.run("--max-steps", "1", "--sources", str(catalog))
        if done.returncode == 0:
            return case, web, done
        assert done.returncode == 2, done.stderr
        driver.responder()
    raise AssertionError(f"no end: {driver.runs}")


def fetch_records(case):
    return [read(p) for p in sorted((case.cycle / "fetches").glob("*/fetch.json"))]


def claim_lines(case, mark):
    """Return (statement, [relative links]) for each `- [mark] ...` line of the report's claims section."""
    text = (case.cycle / "report.md").read_text()
    section = text.split("## 主張と根拠", 1)[1].split("\n## ", 1)[0]
    rows = []
    for line in section.splitlines():
        if line.startswith(f"- [{mark}]"):
            statement, _, links = line[len(mark) + 4:].partition(" — ")
            rows.append((statement.strip(), re.findall(r"\]\(([^)]+)\)", links)))
    return rows


class RunOnFixtureTests(unittest.TestCase):
    def run_case(self, name, change=None):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return (tmp.name, *run_task(tmp.name, name, change))

    def test_6b01_run_on_the_fixture_web(self):
        _, case, web, done = self.run_case("a")
        summary = json.loads(done.stdout)
        self.assertEqual((summary["status"], summary["retrieved"], summary["unobtainable"]), ("closed", 3, 2))
        state = case.state
        nodes = state["nodes"]
        root = nodes[state["tree"]["root_node_id"]]
        pre = nodes[state["single_cycle"]["preliminary_node_id"]]
        self.assertEqual((state["tree"]["status"], root["round"]), ("answered", 3))
        # Preliminary phase: a search, then pages found in its result, then a research leaf per retrieved page.
        order = [(nodes[c]["kind"], nodes[c]["request"]["type"] if nodes[c]["kind"] == "acquire" else None)
                 for c in pre["children"]]
        self.assertEqual(order, [("acquire", "search")] + [("acquire", "page")] * 4 + [("research", None)] * 2)
        pages = [nodes[c] for c in pre["children"] if nodes[c]["kind"] == "acquire"][1:]
        self.assertEqual({n["status"] for n in pages}, {"answered", "failed"})
        # Planning made branches, each of which answered; the root summarized them in round 3.
        branches = [nodes[c] for c in root["children"] if c != pre["node_id"]]
        self.assertGreaterEqual(len(branches), 2)
        self.assertEqual({b["status"] for b in branches}, {"answered"})
        self.assertEqual([s["round"] for s in state["slices"] if s["node_id"] == root["node_id"]], [1, 2, 3])
        # The report tells fact (linked to the retrieved page), inference and the two unobtainable sources.
        report = (case.cycle / "report.md").read_text()
        facts, inference = claim_lines(case, "事実"), claim_lines(case, "推定")
        self.assertTrue(facts and inference)
        for statement, links in facts:
            self.assertTrue(any((case.cycle / link).read_text().count(statement.split("。")[0]) for link in links), statement)
            self.assertTrue(all(link.startswith("fetches/") for link in links))
        self.assertTrue(all(not links for _, links in inference))
        failed = report.split("## 取得できなかった資料", 1)[1].split("\n## ", 1)[0]
        self.assertIn("archive-2019.html — ページが見つからない（acquire_not_found", failed)
        self.assertIn("minutes.html — robots.txt で取得が許されていない（acquire_robots_disallowed", failed)
        # Fixture transport only, no body of the forbidden path, no connection outside the table.
        records = fetch_records(case)
        self.assertEqual({r["transport"] for r in records}, {"fixture"})
        table = read(web / "responses.json")["responses"]
        calls = web_calls(web)
        self.assertTrue(set(calls) <= set(table), set(calls) - set(table))
        self.assertNotIn("https://lib.hoshigawa.example.net/private/minutes.html", calls)
        self.assertEqual(violations(case.root, case.directory), [])
        self.assertEqual(acquire_violations(case.root, case.directory), [])

    def test_6b02_changing_only_the_numbers_changes_the_conclusion(self):
        _, one, _, _ = self.run_case("a")
        _, two, _, _ = self.run_case("b", ("18% 増えた", "7% 減った"))
        texts = [(c, (c.cycle / "report.md").read_text()) for c in (one, two)]
        self.assertIn("試行期間の利用は増加した", texts[0][1])
        self.assertIn("試行期間の利用は減少した", texts[1][1])
        self.assertNotIn("減少", texts[0][1])
        self.assertNotIn("増加", texts[1][1])
        for case, figure in ((one, "18%"), (two, "7%")):
            facts = [row for row in claim_lines(case, "事実") if figure in row[0]]
            self.assertEqual(len(facts), 1, figure)
            statement, links = facts[0]
            own = [case.cycle / link for link in links]
            self.assertTrue(all(p.resolve().is_relative_to(case.directory.resolve()) for p in own))
            self.assertTrue(any(figure in p.read_text() for p in own), figure)
            self.assertEqual({r["transport"] for r in fetch_records(case)}, {"fixture"})
            self.assertEqual(violations(case.root, case.directory), [])
        self.assertNotIn("18%", texts[1][1])


class CheckSourcesTests(unittest.TestCase):
    def check(self, tmp, catalog, *urls):
        web = Path(tmp) / "web"
        shutil.copytree(WEB, web, dirs_exist_ok=True)
        env = {**os.environ, "DEEPALPHA_WEB_FIXTURE": str(web / "responses.json"),
               "PYTHONPATH": f"{HERE / 'support/nonet'}:{SRC}"}
        args = [sys.executable, "-m", "deepalpha", "--data-dir", str(Path(tmp) / "data"), "check-sources",
                "--sources", str(catalog)]
        for url in urls:
            args += ["--url", url]
        return web, subprocess.run(args, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)

    def test_6b03_check_sources(self):
        with TemporaryDirectory() as tmp:
            urls = ("https://other.example.com/page", "https://www.hoshigawa.example.org/search?q=a",
                    "ftp://www.hoshigawa.example.org/x", "not a url")
            web, done = self.check(tmp, WEB / "catalog.json", *urls)
            self.assertEqual(done.returncode, 0, done.stderr)
            rows = json.loads(done.stdout)
            self.assertEqual([(r["source"], r["decision"]) for r in rows], [
                ("city", "allowed"), ("library", "allowed"), ("council", "disallowed"),
                (None, "outside"), ("city", "allowed"), (None, "outside"), (None, "outside")])
            self.assertEqual(rows[2]["reason"], "acquire_robots_disallowed")
            self.assertEqual([r["url"] for r in rows[:3]], [
                "https://www.hoshigawa.example.org/", "https://lib.hoshigawa.example.net/",
                "https://council.hoshigawa.example.com/"])
            calls = web_calls(web)  # robots.txt only, one per host; no body
            self.assertEqual(sorted(calls), sorted(set(calls)))
            self.assertTrue(calls and all(url.endswith("/robots.txt") for url in calls), calls)
            self.assertFalse((Path(tmp) / "data").exists())  # no host record anywhere

    def test_6b03_invalid_catalog(self):
        with TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text(json.dumps({"catalog_version": 1, "entries": []}))
            web, done = self.check(tmp, bad)
            self.assertEqual(done.returncode, 1)
            self.assertEqual(done.stdout, "")
            self.assertFalse((web / "web-calls.jsonl").exists())
            bad.write_text("{")
            self.assertEqual(self.check(tmp, bad)[1].returncode, 1)

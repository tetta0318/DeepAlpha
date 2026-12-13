"""Stop `advance` processes at each acquire stop point and run again on the fixed web (6A-15).

Every case runs separate CLI processes: the stopped one exits 86 at DEEPALPHA_STOP_AT, the next one
continues. The fixture web records every GET in web-calls.jsonl, so repeated fetches are countable.
"""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deepalpha.workflow import create_task, submit_task, verify_fetch
from support import FAKE, Scenario, catalog_bytes, read
from support.fake_web import fixture_web, web_calls
from support.invariants import acquire_violations

URL = "https://stats.example.go.jp/table"
PAGE = {"type": "page", "source": "gov-stats", "url": URL}
POINTS = ("acquire.prepared", "acquire.body_written", "acquire.fetched", "acquire.finalized",
          "acquire.result_written")
FIRST, SECOND = "<p>最初の本文</p>", "<p>二度目の本文</p>"
# Which body ends up in the files: a stop before the GET or before fetch.json commits fetches again.
REFETCHED = {"acquire.prepared": True, "acquire.body_written": True, "acquire.fetched": False,
             "acquire.finalized": False, "acquire.result_written": False}


def make(root):
    case = Scenario(Path(root))
    case.v2 = True
    case.task = create_task(case.root / "data", "夜間開館を試行する条件は？", attachments=[case.root / "short.md"])
    case.directory = case.root / "data/tasks" / case.task
    case.cycle = case.directory / "cycles/1"
    case.env = {"DEEPALPHA_WEB_FIXTURE": str(fixture_web(case.root, {URL: FIRST}))}
    case.root_id = submit_task(case.root / "data", case.task, config=case.config, project_id="test", command=FAKE,
                               kind="thought", purpose="single_cycle", catalog=catalog_bytes())["slice_id"]
    case.complete(case.root_id, "spawn", [("thought", "背景", 1)])
    case.advance()
    case.pre = case.node("背景")["slice_id"]
    case.complete(case.pre, "spawn", [("acquire", "人口は？", None, PAGE)])
    return case


def targets(case):
    return web_calls(case.root).count(URL)


class AcquireRecoveryTests(unittest.TestCase):
    def check_clean(self, case, label):
        state = case.state
        acquire = [n for n in state["nodes"].values() if n["kind"] == "acquire"]
        self.assertEqual(len(acquire), 1, label)
        pairs = [(f["node_id"], f["attempt"]) for f in state["fetches"]]
        self.assertEqual(len(pairs), len(set(pairs)), label)
        self.assertEqual(acquire_violations(case.root, case.directory), [], label)
        for fetch in state["fetches"]:
            verify_fetch(case.directory, state, fetch["fetch_id"])
        return acquire[0]

    def exercise(self, point, attempt):
        label = f"{point} attempt {attempt}"
        with TemporaryDirectory() as tmp:
            case = make(tmp)
            before = 0
            if attempt == 2:
                fixture_web(case.root, {URL: 503})
                self.assertEqual(case.advance().returncode, 0, label)
                node = case.state["nodes"][case.node("人口は？")["node_id"]]
                self.assertEqual((node["status"], len(case.state["fetches"])), ("pending", 1), label)
                before = targets(case)
                fixture_web(case.root, {URL: FIRST})
            stopped = case.advance(check=False, stop_at=point)
            self.assertEqual(stopped.returncode, 86, f"{label}: {stopped.stderr}")
            fetches = [f["fetch_id"] for f in case.state["fetches"]]
            self.assertEqual(len(fetches), attempt, label)
            last = fetches[-1]
            if point == "acquire.prepared":
                self.assertEqual(case.state["fetches"][-1]["status"], "prepared", label)
                self.assertFalse((case.cycle / "fetches" / last).exists(), label)
            if attempt == 2:
                self.assertNotEqual(last, fetches[0], label)
            fixture_web(case.root, {URL: SECOND})
            done = case.advance(check=False)
            self.assertEqual(done.returncode, 0, f"{label}: {done.stderr}")
            node = self.check_clean(case, label)
            state = case.state
            self.assertEqual([f["fetch_id"] for f in state["fetches"]], fetches, label)  # the retry ID survived
            self.assertEqual((node["status"], node["attempt"], node["fetch_id"]), ("answered", attempt, last), label)
            expected = SECOND if REFETCHED[point] else FIRST
            body = (case.cycle / "fetches" / last / "text.md").read_text()
            self.assertIn(expected.removeprefix("<p>").removesuffix("</p>"), body, label)
            self.assertIn(body, (case.cycle / "fetches" / last / "result.md").read_text(), label)
            fetch = read(case.cycle / "fetches" / last / "fetch.json")
            self.assertEqual(fetch["transport"], "fixture", label)
            self.assertTrue((case.directory / "sources/hosts/stats.example.go.jp.json").is_file(), label)
            self.assertEqual(targets(case) - before, 2 if point == "acquire.body_written" else 1, label)
            return label

    def test_6a15_stops_on_the_first_attempt(self):
        with ThreadPoolExecutor(5) as pool:
            for job in [pool.submit(self.exercise, point, 1) for point in POINTS]:
                self.assertTrue(job.result())

    def test_6a15_stops_on_the_second_attempt(self):
        with ThreadPoolExecutor(5) as pool:
            for job in [pool.submit(self.exercise, point, 2) for point in POINTS]:
                self.assertTrue(job.result())

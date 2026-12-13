"""Source probe of a version 2 continuous task on the fixture web (7B-08): changes, failures and the next cycle."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from deepalpha.workflow import create_task, run_continuous

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
from support import FAKE
from support.auto import Responder
from support.fake_web import forbid_network, web_calls
from support.web_model import WebScenario, web_model

WEB = HERE.parent / "docs/fixtures/web"
REQUEST = "星川市立図書館の夜間開館の試行結果は？"
T0 = datetime(2026, 5, 1, 9, 0, 0, tzinfo=timezone.utc)
NIGHT = "https://www.hoshigawa.example.org/reports/night-trial.html"
SURVEY = "https://lib.hoshigawa.example.net/files/survey.pdf"
SEARCH_PREFIX = "https://www.hoshigawa.example.org/search?q="


def stage(root):
    """Copy the fixture web under ``root`` with the fake PDF extractor; return (web directory, catalog bytes)."""
    web = Path(root) / "web"
    shutil.copytree(WEB, web)
    data = json.loads((web / "catalog.json").read_text())
    data["pdf_command"] = [sys.executable, str(HERE / "support/fake_pdftotext.py"), "{input}"]
    (web / "catalog.json").write_text(json.dumps(data, ensure_ascii=False))
    return web, (web / "catalog.json").read_bytes()


class ProbeBase(TestCase):
    def setUp(self):
        guard = forbid_network()
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.web, self.catalog = stage(root)
        (root / "case").mkdir()
        self.case = case = WebScenario(root / "case")
        self.data = case.root / "data"
        case.task = create_task(self.data, REQUEST, repeat="continuous", review_hours=2)
        case.directory = self.data / "tasks" / case.task
        case.use_cycle(1)
        env = patch.dict(os.environ, {"LOCK_TASK": case.task, "LOCK_CYCLE": "auto", "STOP_AFTER": "",
                                      "DEEPALPHA_WEB_FIXTURE": str(self.web / "responses.json")})
        env.start()
        self.addCleanup(env.stop)
        self.now = T0
        self.responder = Responder(case, web_model(case), "", follow=True)
        first = self.run_it(self.catalog)
        self.assertEqual((first["status"], first["cycle"], first["next_review_at"]),
                         ("waiting_review", 1, "2026-05-01T11:00:00Z"))
        self.queue_before = self.keys()

    def run_it(self, catalog=None, steps=120):
        case = self.case
        return run_continuous(self.data, case.task, config=case.config, project_id="test", command=FAKE,
                              poll_seconds=0.5, sleep=self.responder, max_steps=steps, catalog=catalog,
                              clock=lambda: self.now)

    def ops(self):
        return json.loads((self.case.directory / "ops.json").read_text())

    def keys(self):
        return sorted(json.loads((self.case.root / "queue.json").read_text()))

    def cycles(self):
        return sorted(p.name for p in (self.case.directory / "cycles").iterdir())

    def probes(self):
        folder = self.case.directory / "review/probes"
        return {p.name: json.loads(p.read_text()) for p in sorted(folder.iterdir())} if folder.is_dir() else {}

    def edit_web(self, edit):
        path = self.web / "responses.json"
        manifest = json.loads(path.read_text())
        edit(manifest["responses"])
        path.write_text(json.dumps(manifest))

    def fail_urls(self, *urls):
        def edit(responses):
            for url, value in list(responses.items()):
                if any(url == u or (u == SEARCH_PREFIX and url.startswith(u)) for u in urls):
                    responses[url] = {"status": 503, "headers": {}, "body_text": "", "error": None}
        self.edit_web(edit)

    def at_due(self, hours=2):
        self.now = T0 + timedelta(hours=hours)


class ProbeTests(ProbeBase):
    def test_7b08_a_no_change_moves_the_due_time_and_starts_nothing(self):
        self.at_due()
        calls = len(web_calls(self.web))
        result = self.run_it()
        self.assertEqual((result["status"], result["reason"], result["next_review_at"], result["steps"]),
                         ("waiting_review", "no_change", "2026-05-01T13:00:00Z", 0))
        self.assertEqual((self.cycles(), self.keys()), (["1"], self.queue_before))  # no Gleaner registration
        record = self.probes()["1-1.json"]
        self.assertEqual((record["result"], record["changed"], len(record["urls"])), ("unchanged", [], 3))
        self.assertGreater(len(web_calls(self.web)), calls)  # the pages were fetched again
        for item in record["urls"]:
            self.assertEqual(item["previous_sha256"], item["current_sha256"])
        self.assertNotIn("夜間", json.dumps(record, ensure_ascii=False))  # no page text is stored
        self.assertEqual(self.run_it()["next_review_at"], "2026-05-01T13:00:00Z")  # not due again: nothing is probed
        self.assertEqual(list(self.probes()), ["1-1.json"])

    def test_7b08_b_a_changed_basis_page_starts_one_second_cycle_with_the_url_in_the_handoff(self):
        page = self.web / "pages/night-trial.html"
        page.write_text(page.read_text() + "<p>更新</p>")
        self.at_due()
        result = self.run_it()
        self.assertEqual((result["status"], result["cycle"]), ("waiting_review", 2))
        self.assertEqual(self.cycles(), ["1", "2"])
        record = self.probes()["1-1.json"]
        self.assertEqual((record["result"], record["changed"]), ("changed", [NIGHT]))
        self.assertEqual(self.ops()["consumed_source"], None)
        state = json.loads((self.case.directory / "cycles/2/state.json").read_text())
        root = state["origin"]["root_slice_id"]
        self.assertEqual(state["origin"]["probe"]["path"], "review/probes/1-1.json")
        self.assertEqual(len([k for k in self.keys() if k not in self.queue_before and k.endswith(f":2:{root}")]), 1)
        handoff = (self.case.directory / state["origin"]["handoff"]["path"]).read_text()
        self.assertIn(NIGHT, handoff)
        self.assertNotIn(SURVEY, handoff)
        first = json.loads((self.case.directory / "cycles/1/state.json").read_text())
        self.assertFalse({f["fetch_id"] for f in first["fetches"]} & {f["fetch_id"] for f in state["fetches"]})
        self.assertTrue((self.case.directory / "cycles/2/changes.md").is_file())
        self.assertEqual(list(self.probes()), ["1-1.json"])  # cycle 2's own probe would be named 2-1

    def test_7b08_c_a_changed_url_that_answers_503_is_not_a_change_and_keeps_its_old_value(self):
        self.fail_urls(NIGHT)
        self.at_due()
        result = self.run_it()
        self.assertEqual((result["reason"], result["next_review_at"]), ("no_change", "2026-05-01T13:00:00Z"))
        self.assertEqual((self.cycles(), self.keys()), (["1"], self.queue_before))
        first = {(i["url"]): i for i in self.probes()["1-1.json"]["urls"]}
        self.assertEqual((first[NIGHT]["status"], first[NIGHT]["current_sha256"], first[NIGHT]["reason"]),
                         ("failed", None, "acquire_server_error"))
        self.edit_web(lambda r: r.update({NIGHT: json.loads((WEB / "responses.json").read_text())["responses"][NIGHT]}))
        self.at_due(4)
        again = self.run_it()
        self.assertEqual((again["reason"], self.cycles()), ("no_change", ["1"]))
        second = {i["url"]: i for i in self.probes()["1-2.json"]["urls"]}
        self.assertEqual(second[NIGHT]["previous_sha256"], first[NIGHT]["previous_sha256"])
        self.assertEqual(second[NIGHT]["status"], "unchanged")

    def test_7b08_d_all_failures_are_probe_failed_and_move_the_due_time(self):
        self.fail_urls(NIGHT, SURVEY, SEARCH_PREFIX)
        self.at_due()
        result = self.run_it()
        self.assertEqual((result["status"], result["reason"], result["next_review_at"]),
                         ("waiting_review", "probe_failed", "2026-05-01T13:00:00Z"))
        self.assertEqual((self.cycles(), self.keys(), self.probes()["1-1.json"]["result"]),
                         (["1"], self.queue_before, "probe_failed"))

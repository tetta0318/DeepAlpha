"""The operating procedure end to end (7C-08): three tasks, one move at a time, a killed process, a stop, a drain,
a restart and a review, each step through its own CLI process (design: multi_cycle_ops_v01, 運用手順)."""

import hashlib
import json
from pathlib import Path
import shutil
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import FAKE
from support.auto import Responder, multi_script
from support.fleet import Fleet

STOPPED = 86
T0 = "2026-05-01T09:00:00Z"
HOURS = 2


def conclusions(base, texts):
    """Wrap a script so that the root answer of cycle n says texts[n - 1]."""
    def respond(state, node, material):
        action, children, summary, answer, *rest = base(state, node, material)
        if answer == "結論":
            answer = texts[min(state["cycle"], len(texts)) - 1]
        return (action, children, summary, answer, *rest)
    return respond


class OpsProcedure(Fleet):
    def setUp(self):
        super().setUp()
        shutil.rmtree(self.directory(self.first))  # the Scenario task is not one of the three
        self.case.env = {"LOCK_TASK": "*", "LOCK_CYCLE": "auto", "TEST_NOW": T0}
        self.watch = self.case.root / "配置表.md"
        self.watch.write_text("必要人数は未定\n", encoding="utf-8")
        self.h = self.create("high", "continuous", "夜間開館の要員", watch_file=self.watch, review_hours=HOURS)
        self.n = self.create("normal", "3", "運用費の比較")
        self.l = self.create("low", "once", "開館日一覧")
        self.workers = {
            self.h: Responder(self.case, conclusions(multi_script([[]]), ["必要人数は未定", "必要人数は2名"]), "", follow=True),
            self.n: Responder(self.case, multi_script([["運用費の内訳"], []]), "", follow=True),
        }

    def step(self, tasks, stop_at=None):
        """One fake-Gleaner move for each given task, then one dispatch opportunity in a new process."""
        for task in tasks:
            self.at(task)
            self.workers[task]()
        done = self.cli(*self.dispatch_args("--turns", "1"), stop_at=stop_at)
        if stop_at is None:
            self.assertEqual(done.returncode, 0, done.stderr)
        return done

    def show(self, task):
        done = self.cli("show", task)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def cycle_dir(self, task, number):
        return self.directory(task) / "cycles" / str(number)

    def root_keys(self, task, number):
        """Queue keys of the root of ``number`` (none while the cycle has no state yet)."""
        state = self.directory(task) / "cycles" / str(number) / "state.json"
        if not state.exists():
            return []
        root = json.loads(state.read_text(encoding="utf-8")).get("origin", {}).get("root_slice_id")
        return [k for k in self.keys(task) if k.split(":")[2:] == [str(number), root]]

    def keys_of(self, task, number=None):
        return [k for k in self.keys(task) if number is None or k.split(":")[2] == str(number)]

    def drive_until(self, tasks, done, limit=120):
        for _ in range(limit):
            if done():
                return
            self.step(tasks)
        self.fail("The procedure did not reach the expected state.")

    def test_7c08_three_tasks_stop_restart_review_and_two_reports_each(self):
        h, n, l = self.h, self.n, self.l
        # 1-2: one move at a time; the first roots go to H, N, L in priority order
        self.step([])
        self.assertEqual([k.split(":")[1] for k in self.keys()], [h])
        # L gets its one move and its job is frozen in the active state; H and N run on
        self.drive_until([h, n], lambda: self.keys(l) != [] and self.keys(n) != [])
        l_slice = self.keys_of(l)[0].split(":")[3]
        self.at(l)
        self.case.status(l_slice, "active", 1)
        # N closes its first cycle with an open question; the process that registers its second root is ended
        # right after Gleaner accepted it (the job is queued, the answer is not recorded)
        for turn in range(200):  # every other process is ended after an acceptance; the next one replays the held key
            done = self.step([h, n], stop_at="submit.enqueued" if turn % 2 == 0 else None)
            if done.returncode == STOPPED and self.root_keys(n, 2):
                break
        else:
            self.fail("N never reached its second cycle.")
        n_key = self.root_keys(n, 2)[0]
        self.drive_until([h], lambda: self.show(h)["ops_status"] == "waiting_review")
        first = self.show(h)
        self.assertEqual(first["latest_report"], "cycles/1/report.md")
        report = (self.directory(h) / first["latest_report"]).read_text(encoding="utf-8")
        self.assertIn("必要人数は未定", report)
        h_sha = hashlib.sha256(report.encode("utf-8")).hexdigest()
        self.assertEqual(self.read(n, "cycles/2/submission.json")["idempotency_key"], n_key)  # the held key was replayed
        self.assertEqual(self.root_keys(n, 2), [n_key])
        self.assertEqual(self.show(n)["cycle"], 2)
        # L is stopped while its job is active, and the job succeeds late
        stop = self.cli("stop", l)
        self.assertEqual(stop.returncode, 0, stop.stderr)
        registered = len(json.loads(stop.stdout)["registered"])
        self.assertEqual(registered, 1)
        self.at(l)
        self.case.status(l_slice, "succeeded")

        # 3: new processes see the same facts
        self.assertEqual(self.show(h)["ops_status"], "waiting_review")
        self.assertEqual(self.read(n, "cycles/2/submission.json")["idempotency_key"], n_key)
        drained = self.cli("drain", l, "--gleaner-command", FAKE)
        self.assertEqual(drained.returncode, 0, drained.stderr)
        self.assertEqual(len(json.loads(drained.stdout)["terminal"]), registered)
        self.assertEqual((self.show(l)["ops_status"], self.show(l)["reason"]), ("stopped", "user_stopped"))
        self.case.env["TEST_NOW"] = "2026-05-01T12:00:00Z"  # past the due time, the file not changed
        for _ in range(2):
            self.step([])
        self.assertFalse(self.cycle_dir(h, 2).exists())
        self.assertEqual(self.show(h)["ops_status"], "waiting_review")
        self.drive_until([n], lambda: self.show(n)["ops_status"] == "closed")
        self.assertEqual(self.root_keys(n, 2), [n_key])
        self.assertEqual([e["type"] for e in self.events_of(n)], ["report", "report"])
        self.assertEqual(self.show(n)["reason"], "sufficient")

        # 4: the file changes, review, dispatch, and the fake worker again
        self.watch.write_text("必要人数は2名\n", encoding="utf-8")
        review = self.cli("review", h)
        self.assertEqual(review.returncode, 0, review.stderr)
        self.assertEqual(json.loads(review.stdout)["result"], "pending")
        self.drive_until([h], lambda: self.cycle_dir(h, 2).joinpath("changes.md").exists()
                         and self.show(h)["ops_status"] == "waiting_review")
        changes = (self.cycle_dir(h, 2) / "changes.md").read_text(encoding="utf-8")
        new = self.watch.read_bytes()
        stored = self.directory(h) / "review/sources" / (hashlib.sha256(new).hexdigest() + ".md")
        self.assertEqual(stored.read_bytes(), new)  # the received version is kept as it was
        root = self.read(h, "cycles/2/state.json")["origin"]["root_slice_id"]
        self.assertEqual((self.cycle_dir(h, 2) / "slices" / root / "review-source.md").read_bytes(), new)
        self.assertIn(h_sha, changes)  # the old side is the first report that was noted before the restart

        # two reports each for H and N, one stop for L; the figures noted before the restart are unchanged
        events = {task: self.events_of(task) for task in (h, n, l)}
        self.assertEqual([(e["cycle"], e["type"]) for e in events[h]], [(1, "report"), (2, "report")])
        self.assertEqual([(e["cycle"], e["type"]) for e in events[n]], [(1, "report"), (2, "report")])
        self.assertEqual([(e["cycle"], e["type"]) for e in events[l]], [(1, "stopped")])
        self.assertEqual(events[h][0]["report"]["sha256"], h_sha)
        self.assertEqual(events[h][1]["changes"]["path"], "cycles/2/changes.md")
        self.assertIn(events[h][1]["report"]["sha256"], changes)
        self.assertEqual(self.root_keys(n, 2), [n_key])
        self.assertEqual(len(self.read(l, "stop.json")["registered"]), registered)
        self.assertEqual(len(self.keys_of(l)), registered)
        self.check_no_mixing(events)
        context = (self.directory(h) / "context.md").read_text(encoding="utf-8")
        self.assertIn("- 運用状態: 第2周 waiting_review", context)
        self.assertIn("(cycles/2/report.md)", context)
        self.assertIn("(cycles/2/changes.md)", context)
        old = self.cli("tree", h, "--cycle", "1")  # a past tree does not move the present position
        self.assertEqual(old.returncode, 0, old.stderr)
        self.assertEqual((self.directory(h) / "context.md").read_text(encoding="utf-8"), context)

    def events_of(self, task):
        done = self.cli("events", task)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def check_no_mixing(self, events):
        """Every input of every registration lives under its own task, and no report cites another task."""
        for task in events:
            for path in (self.directory(task) / "cycles").rglob("submission.json"):
                record = json.loads(path.read_text(encoding="utf-8"))
                for source in record["submission"]["payload"]["sources"]:
                    self.assertTrue(source.startswith(f"deepalpha/{task}/"), source)
            for path in (self.directory(task) / "cycles").rglob("report.md"):
                text = path.read_text(encoding="utf-8")
                for other in set(events) - {task}:
                    self.assertNotIn(other, text)

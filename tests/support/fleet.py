"""Several tasks in one data directory, driven by dispatch and stop (7C): a base TestCase with a fake Gleaner."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from deepalpha.workflow import create_task, dispatch

from . import FAKE, HERE, Scenario, put
from .fake_web import forbid_network


class Fleet(TestCase):
    def setUp(self):
        guard = forbid_network()
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.case = Scenario(Path(tmp.name))  # its own task is the first one of the fleet
        self.data = self.case.root / "data"
        self.case.env = {"LOCK_TASK": "*", "LOCK_CYCLE": "1"}
        env = patch.dict(os.environ, {"LOCK_TASK": "*", "LOCK_CYCLE": "1", "STOP_AFTER": ""})
        env.start()
        self.addCleanup(env.stop)
        self.first = self.case.task

    def create(self, priority="normal", repeat="once", request="夜間開館の配置は？", **extra):
        return create_task(self.data, request, priority=priority, repeat=repeat,
                           attachments=[self.case.root / "short.md"], **extra)

    def directory(self, task):
        return self.data / "tasks" / task

    def at(self, task, cycle=1):
        """Point the Scenario helpers (submission, state, complete, status) at one task and cycle."""
        self.case.task, self.case.directory = task, self.directory(task)
        self.case.use_cycle(cycle)
        self.case.root_id = task if cycle == 1 else self.case.state["origin"]["root_slice_id"]
        return self.case

    def dispatch(self, project="test", **options):
        return dispatch(self.data, config=self.case.config, project_id=project, command=FAKE, **options)

    def queue(self):
        path = self.case.root / "queue.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def keys(self, task=None):
        return [key for key in self.queue() if task is None or key.split(":")[1] == task]

    def calls(self, command="enqueue"):
        path = self.case.root / "calls.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [row for row in rows if row["command"] == command]

    def faults(self, *faults):
        put(self.case.root / "faults.json", list(faults))

    def read(self, task, name):
        return json.loads((self.directory(task) / name).read_text())

    def dispatch_record(self):
        return json.loads((self.data / "dispatch.json").read_text())

    def dispatch_args(self, *extra):
        return ("dispatch", "--gleaner-config", str(self.case.config), "--project-id", "test",
                "--gleaner-command", FAKE, *extra)

    def cli(self, *args, stop_at=None):
        """Run one CLI process without checking its exit status."""
        return self.case.cli(*args, check=False, stop_at=stop_at)

    def spawn(self, *args, stop_at=None):
        """Start a CLI process that runs beside others (a real race); wait with .communicate()."""
        env = {**os.environ, "PYTHONPATH": str(HERE.parents[1] / "src"), "LOCK_TASK": "*", "LOCK_CYCLE": "1",
               "STOP_AFTER": "", "TEST_IDS": "[]"}
        env.pop("DEEPALPHA_STOP_AT", None)
        if stop_at is not None:
            env["DEEPALPHA_STOP_AT"] = stop_at
        return subprocess.Popen([sys.executable, str(HERE / "run_cli.py"), "--data-dir", str(self.data), *args],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                stdin=subprocess.DEVNULL)

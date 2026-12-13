"""Drive scenario R through separate `run` processes, stopping at chosen points.

`reference_case(tmp)` builds the single-attachment task; `Driver.finish(stop=...)` repeats
`run --max-steps 1` with a Responder call between, passing DEEPALPHA_STOP_AT only on calls
whose pre-call state meets the target condition (T0, T-resume, T-retry, T-final).
"""

import json
from pathlib import Path

from . import FAKE, Scenario
from .auto import Responder, reference_script
from .invariants import TERMINAL


def reference_case(root):
    case = Scenario(Path(root))
    case.source.write_text("対象は中央館。")
    case.task = case.cli("create", "夜間開館は？", "--attach", str(case.source)).stdout.strip()
    case.directory = case.root / "data/tasks" / case.task
    case.cycle = case.directory / "cycles/1"
    return case


def read_state(case):
    path = case.cycle / "state.json"
    return json.loads(path.read_text()) if path.exists() else {}


def _resumable(state, node):
    return node["status"] == "waiting_children" and all(
        state["nodes"][c]["status"] in TERMINAL for c in [*node["children"], *node.get("digests", [])])


def t0(state):
    return True


def t_resume(state):
    return any(n["kind"] == "thought" and _resumable(state, n) for n in state.get("nodes", {}).values())


def t_retry(state):
    slices = {s["slice_id"]: s for s in state.get("slices", [])}
    return any(n["status"] == "pending" and slices.get(n["slice_id"], {}).get("status") == "failed"
               for n in state.get("nodes", {}).values())


def t_final(state):
    if not state.get("nodes"):
        return False
    root = state["nodes"][state["tree"]["root_node_id"]]
    return state["tree"]["status"] == "answered" or (root["round"] >= 2 and _resumable(state, root))


def collectable(case):
    """Whether the next advance would collect a finished slice (the fake reports it succeeded or failed)."""
    for entry in read_state(case).get("slices", []):
        path = case.root / "status" / entry["slice_id"]
        if entry.get("status") == "submitted" and path.exists() and \
                json.loads(path.read_text())["state"] in ("succeeded", "failed"):
            return True
    return False


CONDITIONS = {"T0": t0, "T-resume": t_resume, "T-retry": t_retry, "T-final": t_final}


class Driver:
    def __init__(self, case, respond=None):
        self.case = case
        self.responder = Responder(case, respond or reference_script(), "対象は中央館。")
        self.runs = []

    def run(self, *extra, stop_at="", check=False):
        args = ["run", self.case.task, "--gleaner-command", FAKE, "--poll-seconds", "0.01",
                "--gleaner-config", str(self.case.config), "--project-id", "test", *extra]
        done = self.case.cli(*args, check=check, stop_at=stop_at)
        self.runs.append(done.returncode)
        return done

    def finish(self, stop=None, limit=120, halt=False):
        """Run to the end; ``stop`` is (condition name, STOP_AT value). Return whether it fired.

        A single advance step collects, resumes and prepares in one call, so T-resume,
        T-retry and T-final never hold before a call unless an earlier call died after
        `advance.ingested`. For those conditions a preparatory stop at `advance.ingested`
        is made to expose the durable state before the target stop.
        With ``halt`` the loop returns right after the target stop fires.
        """
        fired = prepared_last = False
        for _ in range(limit):
            target, prepare = "", False
            if stop and not fired:
                if CONDITIONS[stop[0]](read_state(self.case)):
                    target = stop[1]
                elif stop[0] != "T0" and not prepared_last and collectable(self.case):
                    target, prepare = "advance.ingested#1", True
            prepared_last = prepare
            done = self.run("--max-steps", "1", stop_at=target)
            if done.returncode == 86:
                if not prepare:
                    fired = True
                    if halt:
                        return True
            elif done.returncode == 0:
                return fired
            elif done.returncode != 2:
                raise AssertionError(f"run exited {done.returncode}: {done.stderr}")
            self.responder()
        raise AssertionError(f"no finish in {limit} runs: {self.runs}")

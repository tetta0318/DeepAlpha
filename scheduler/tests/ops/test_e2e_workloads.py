"""P3.2 shared queue code and the offline rehearsal of P3.3 (fake App Server + real CodexExecutor + Worker)."""

import json
import os
import random
import time

import pytest
from support.fake_appserver import FakeAppServer, result_json
from support.core_env import THU_NOON, profile
from support.workload_fixtures import BASE, CAND, DEV_PAYLOAD, EXEC, SUBMISSION, FakeGit, dev_output

from allowance_scheduler.codex.executor import CodexExecutor
from allowance_scheduler.interfaces import (
    FakeClock,
    ResultStatus,
    WorkloadFailure,
    WorkloadFailureKind,
    WorkloadResult,
)
from allowance_scheduler.core.settlement import SettlementConfig
from allowance_scheduler.core.store import Store
from allowance_scheduler.core.taskqueue import RetryPolicy, TaskQueue
from allowance_scheduler.sim.fakes import FakeExecutor, FakeQuotaReader
from allowance_scheduler.core.worker import StepKind, Worker
from allowance_scheduler.ops.wiring import build_registry, executor_policy_for, worker_config_for
from allowance_scheduler.workloads.registry import (
    ProfiledWorkload,
    SliceDef,
    WorkloadProfile,
    WorkloadRegistry,
    artifact_ref,
    parse_task_submission,
    sha256_file,
    verify_artifacts,
)

ONE_SOURCE_PAYLOAD = SUBMISSION["payload"]


def doc_details(status, source=None, note=None, refs=(), fields=None):
    return {"completed_source": source, "source_note": note, "fields": fields or {"summary": None},
            "source_references": list(refs)}


class Rig:
    def __init__(self, tmp_path, respond):
        self.tmp = tmp_path
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "orientation.md").write_text("welcome")
        (tmp_path / "docs" / "first-week.md").write_text("week one")
        (tmp_path / "repo").mkdir()
        self.git = FakeGit()
        self.registry = build_registry(
            document_root=str(tmp_path / "docs"), artifact_root=str(tmp_path / "artifacts"),
            worktree_root=str(tmp_path / "worktrees"), repositories={"deepalpha": str(tmp_path / "repo")},
            execution=EXEC, runner=self.git)
        self.clock = FakeClock(THU_NOON)
        self.quota = FakeQuotaReader(self.clock)
        self.server = FakeAppServer(respond, on_turn_done=lambda: self.quota.add_usage(1))
        self.executor = CodexExecutor(self.server.client, executor_policy_for(self.registry, dispatch_timeout_s=5.0),
                                      clock=self.clock)
        self.store = Store(tmp_path / "sched.db")
        self.queue = TaskQueue(self.store, self.clock)
        self.worker = Worker(
            self.store, "default", profile(), self.quota, self.executor, self.registry.as_mapping(), self.clock,
            settlement=SettlementConfig(), rng=random.Random(1), worker_config=worker_config_for(self.registry),
            sleep=lambda s: (self.clock.advance(s), time.sleep(0.002)))

    def submit(self, submission):
        return self.queue.enqueue(parse_task_submission(submission, self.registry),
                                  workloads=self.registry.as_mapping())

    def run_until_idle(self, limit=20):
        last = None
        for _ in range(limit):
            last = self.worker.run_once()
            if last.kind in (StepKind.WAIT, StepKind.REFUSE, StepKind.OUTSTANDING):
                return last
        return last

    def close(self):
        self.worker.close()
        self.server.close()


@pytest.fixture
def rig(tmp_path):
    made = []

    def make(respond):
        r = Rig(tmp_path, respond)
        made.append(r)
        return r

    yield make
    for r in made:
        r.close()


def doc_responder(calls):
    """one-source x2 then final synthesis, keyed on the prompt the executor really sent."""
    def respond(prompt, params):
        calls.append(prompt)
        if "Read ONLY this source: 'orientation.md'" in prompt:
            return result_json("checkpointed", "read orientation", doc_details("c", "orientation.md", "orientation notes"),
                               progress_marker="o", remaining_work="first-week.md")
        if "Read ONLY this source: 'first-week.md'" in prompt:
            return result_json("checkpointed", "read first week", doc_details("c", "first-week.md", "week notes"),
                               progress_marker="w", remaining_work="synthesis")
        assert "orientation notes" in prompt and "week notes" in prompt  # synthesis sees the recorded evidence
        return result_json("completed", "Onboarding summary", {
            "completed_source": None, "source_note": None, "fields": {"summary": "Be welcome, then work."},
            "source_references": ["orientation.md", "first-week.md"]})
    return respond


def test_offline_rehearsal_document_synthesis_checkpoint_to_completion(rig, tmp_path):
    calls = []
    r = rig(doc_responder(calls))
    sub = {**SUBMISSION, "slices": ["one-source"]}
    task = r.submit(sub)
    final = r.run_until_idle()

    t = r.queue.get_task(task.task_id)
    assert t.state == "succeeded", (t.state, final)
    attempts = r.queue.attempts(task.task_id)
    assert [a.phase for a in attempts] == ["resolved"] * 3 and len(calls) == 3
    # settled ledger: exactly one settled entry per attempt, no leftover reservation
    ledger = r.store.all("SELECT * FROM ledger ORDER BY attempt_id")
    assert len(ledger) == 3 and all(x.status == "settled" and x.charged_bp == 100 for x in ledger)
    # the persisted thread is reused across attempts (resume, not a new thread)
    assert r.server.methods.count("thread/start") == 1 and r.server.methods.count("thread/resume") == 2
    assert t.thread_id == "thread-0001"
    # checkpoint progress was recorded then replaced by the final result
    result = json.loads(tmp_path.joinpath("artifacts", task.task_id, "result.json").read_text())
    assert result["fields"] == {"summary": "Be welcome, then work."}
    assert result["source_references"] == ["orientation.md", "first-week.md"]
    assert result["completed_sources"] == ["orientation.md", "first-week.md"]
    # every turn used the profile's settings, not anything from the payload
    for p in r.server.turn_params:
        assert (p["model"], p["effort"], p["serviceTierForTurn"]) == ("gpt-synthetic", "medium", "default")
        assert p["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}
        assert p["approvalPolicy"] == "never" and p["outputSchema"]["required"][0] == "result_version"
    # an explainable next decision remains (nothing queued: the worker waits, with reasons)
    assert final.kind is StepKind.WAIT and final.reasons
    decision = r.store.one("SELECT * FROM decision ORDER BY rowid DESC LIMIT 1")
    assert decision is not None
    # the artifact reference saved with the final attempt verifies against the artifact root
    saved = json.loads(attempts[-1].result_json)
    refs = saved["result"]["artifacts"]
    assert refs[0]["path"] == f"{task.task_id}/result.json"
    assert verify_artifacts(str(tmp_path / "artifacts"), refs, required_prefix=task.task_id) == []
    assert [json.loads(a.result_json)["result"]["status"] for a in attempts] == [
        "checkpointed", "checkpointed", "completed"]


def test_a_wrong_checkpoint_does_not_complete_and_failures_retry_boundedly(rig):
    calls = []

    def respond(prompt, params):
        calls.append(prompt)
        return result_json("checkpointed", "again", doc_details("c", "orientation.md", "n"),
                           progress_marker="o", remaining_work="more")
    r = rig(respond)
    task = r.submit({**SUBMISSION, "slices": ["one-source"]})
    r.run_until_idle(limit=60)
    t = r.queue.get_task(task.task_id)
    assert t.state != "succeeded"
    # first turn checkpointed; the repeated source is NO_PROGRESS and never completes the task
    assert not os.path.exists(os.path.join(r.registry.get("document-synthesis", 1).profile.artifact_root,
                                           task.task_id, "result.json"))


def test_two_workload_schemas_share_the_same_worker_and_queue_code(rig, tmp_path):
    doc_calls = []
    base_doc = doc_responder(doc_calls)

    def respond(prompt, params):
        if "isolated git worktree" in prompt:
            r.git.head = CAND  # the model "committed" in the worktree
            return dev_output(candidate=CAND, base=BASE)
        if "Slice: whole-section" in prompt:
            return result_json("completed", "whole", {
                "completed_source": None, "source_note": None, "fields": {"summary": "whole summary"},
                "source_references": ["orientation.md"]})
        return base_doc(prompt, params)
    r = rig(respond)
    doc_task = r.submit({**SUBMISSION, "slices": ["whole-section"], "idempotency_key": "doc-1"})
    dev_task = r.submit({
        "schema_version": 1, "project_id": "deepalpha", "idempotency_key": "dev-1",
        "workload": {"kind": "deepalpha-dev", "version": 1}, "priority": 20, "slices": ["implementation"],
        "payload": DEV_PAYLOAD})
    r.run_until_idle()
    assert r.queue.get_task(dev_task.task_id).state == "succeeded"
    assert r.queue.get_task(doc_task.task_id).state == "succeeded"
    kinds = {r.queue.get_task(t.task_id).workload_kind for t in (doc_task, dev_task)}
    assert kinds == {"document-synthesis", "deepalpha-dev"}
    # one worker, one ledger, one policy path served both schemas
    assert len(r.store.all("SELECT * FROM ledger WHERE status='settled'")) >= 1
    sandboxes = {p["sandboxPolicy"]["type"] for p in r.server.turn_params}
    assert "workspaceWrite" in sandboxes
    assert (tmp_path / "artifacts" / dev_task.task_id / "changes.diff").exists()


# ---------------------------------------------- fake workload with model-supplied artifacts


class ArtifactEcho(ProfiledWorkload):
    """A deliberately naive workload: it trusts artifact refs from the model, then must verify them."""

    def details_schema(self, payload):
        return {"type": "object", "additionalProperties": False, "required": ["refs", "marker"],
                "properties": {"refs": {"type": "array", "items": {"type": "object"}},
                               "marker": {"type": "string"}}}

    def resolve_workspace(self, task_id, payload):
        return self.profile.workspace_root

    def build_prompt(self, task_id, payload, slice_def, checkpoint):
        return "echo"

    def finish(self, task_id, attempt_id, payload, checkpoint, envelope):
        from allowance_scheduler.workloads.registry import invalid_output
        refs = envelope["details"]["refs"]
        errors = verify_artifacts(self.profile.artifact_root, refs, required_prefix=task_id)
        if errors:
            return invalid_output(errors[0], retryable=False)
        if envelope["status"] == "checkpointed":
            return WorkloadResult(ResultStatus.CHECKPOINTED, envelope["summary"],
                                  progress_marker=envelope["details"]["marker"], remaining_work="more",
                                  artifacts=tuple(refs))
        return WorkloadResult(ResultStatus.COMPLETED, envelope["summary"], artifacts=tuple(refs))


def echo_env(tmp_path):
    ws, art = tmp_path / "ws", tmp_path / "art"
    ws.mkdir()
    prof = WorkloadProfile(
        kind="echo", version=1,
        input_schema={"type": "object", "additionalProperties": False, "required": ["x"],
                      "properties": {"x": {"type": "string"}}},
        workspace_root=str(ws), artifact_root=str(art), sandbox="read-only", network=False, execution=EXEC,
        timeout_s=60, retry=RetryPolicy(failure_retry_limit=0, backoff_base_s=10, backoff_cap_s=10),
        slices={"s": SliceDef("s", {"short": 100, "weekly": 200}, 60, "go")}, catalog_revision="e1", repeat_safe=True)
    registry = WorkloadRegistry()
    registry.register(ArtifactEcho(prof))
    clock = FakeClock(THU_NOON)
    quota = FakeQuotaReader(clock)
    executor = FakeExecutor(clock, quota, usage_percent=1)
    store = Store(tmp_path / "e.db")
    worker = Worker(store, "default", profile(), quota, executor, registry.as_mapping(), clock,
                    settlement=SettlementConfig(), rng=random.Random(1))
    queue = TaskQueue(store, clock)
    req = parse_task_submission({"schema_version": 1, "project_id": "p", "idempotency_key": "k",
                                 "workload": {"kind": "echo", "version": 1}, "slices": ["s"],
                                 "payload": {"x": "1"}}, registry)
    task = queue.enqueue(req, workloads=registry.as_mapping())
    return worker, executor, queue, task, art


def envelope(status="completed", refs=(), marker="m1"):
    return json.dumps({"result_version": 1, "status": status, "summary": "s", "evidence": [], "progress_marker": marker,
                       "remaining_work": "more" if status != "completed" else None, "follow_up_proposals": [],
                       "details": {"refs": list(refs), "marker": marker}})


def plant(art, task, text="real"):
    d = art / task.task_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "f.txt").write_text(text)
    return f"{task.task_id}/f.txt"


@pytest.mark.parametrize("kind", ["escape", "absolute", "missing", "bad digest", "symlink"])
def test_invalid_artifacts_do_not_complete_the_task(tmp_path, kind):
    worker, executor, queue, task, art = echo_env(tmp_path)
    rel = plant(art, task)
    refs = {
        "escape": {"path": "../../etc/hosts", "sha256": "0" * 64},
        "absolute": {"path": "/etc/hosts", "sha256": "0" * 64},
        "missing": {"path": f"{task.task_id}/none.txt", "sha256": "0" * 64},
        "bad digest": {"path": rel, "sha256": "1" * 64},
    }
    if kind == "symlink":
        outside = tmp_path / "outside.txt"
        outside.write_text("secret")
        os.symlink(outside, art / task.task_id / "l.txt")
        ref = {"path": f"{task.task_id}/l.txt", "sha256": sha256_file(str(outside))}
    else:
        ref = refs[kind]
    executor.output = envelope(refs=[ref])
    for _ in range(6):
        if worker.run_once().kind is not StepKind.RESOLVED:
            break
    t = queue.get_task(task.task_id)
    assert t.state != "succeeded" and t.checkpoint is None
    assert [a.phase for a in queue.attempts(task.task_id)] and executor.dispatch_count >= 1


def test_non_advancing_checkpoint_does_not_complete_or_replace_the_checkpoint(tmp_path):
    worker, executor, queue, task, art = echo_env(tmp_path)
    ref = artifact_ref(str(art), plant(art, task))
    executor.output = envelope("checkpointed", [ref], "m1")
    worker.step()  # an advancing checkpoint yields back to the queue
    t = queue.get_task(task.task_id)
    assert t.state == "queued" and t.checkpoint["progress_marker"] == "m1"
    rev = t.checkpoint_revision
    executor.clock.advance(3600)
    executor.output = envelope("checkpointed", [ref], "m1")  # same marker again: no progress
    worker.step()
    t = queue.get_task(task.task_id)
    assert t.state != "succeeded" and t.checkpoint["progress_marker"] == "m1" and t.checkpoint_revision == rev
    saved = [json.loads(a.result_json or "{}") for a in queue.attempts(task.task_id)]
    assert any((x.get("failure") or {}).get("kind") == "no_progress" for x in saved)


def test_valid_artifact_completes_the_task(tmp_path):
    worker, executor, queue, task, art = echo_env(tmp_path)
    ref = artifact_ref(str(art), plant(art, task))
    executor.output = envelope("completed", [ref])
    worker.run_once()
    t = queue.get_task(task.task_id)
    assert t.state == "succeeded"
    assert verify_artifacts(str(art), [ref], required_prefix=task.task_id) == []

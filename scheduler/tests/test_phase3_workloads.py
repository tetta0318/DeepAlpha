"""P3.2: profiles, payload authority, result contract, artifacts, deepalpha-dev (fake and real git)."""

import json
import os
import shutil
from datetime import timezone

import pytest
from fake_appserver import result_json

from allowance_scheduler.contract import ExecutionProfile
from allowance_scheduler.interfaces import (
    ResultStatus,
    TurnContext,
    WorkloadFailure,
    WorkloadFailureKind,
    WorkloadResult,
)
from allowance_scheduler.store import InvalidTask
from allowance_scheduler.taskqueue import RetryPolicy
from allowance_scheduler.workload_impls import (
    DeepAlphaDevWorkload,
    DocumentSynthesisWorkload,
    RunResult,
    build_registry,
    subprocess_runner,
)
from allowance_scheduler.workloads import (
    ProfiledWorkload,
    SchemaError,
    SliceDef,
    SubmissionError,
    WorkloadProfile,
    WorkloadRegistry,
    artifact_ref,
    check_schema,
    parse_task_submission,
    sha256_file,
    validate_json,
    verify_artifacts,
    write_artifact,
)

EXEC = ExecutionProfile("gpt-synthetic", "medium", "default")
BASE = "b" * 40
CAND = "c" * 40
SUBMISSION = {
    "schema_version": 1, "project_id": "handbook", "idempotency_key": "summarize-onboarding-v2",
    "workload": {"kind": "document-synthesis", "version": 1}, "priority": 10, "dependencies": [],
    "deadline_at": None, "slices": ["whole-section", "one-source"],
    "payload": {"goal": "Summarize the onboarding checklist", "sources": ["orientation.md", "first-week.md"],
                "required_fields": ["summary", "source_references"]},
}


class FakeGit:
    """Runner double: records commands and simulates the handful of git calls the workload makes."""

    def __init__(self):
        self.calls = []
        self.head = BASE
        self.dirty = ""
        self.ancestor = 0
        self.known_base = BASE

    def __call__(self, args, cwd=None):
        self.calls.append((list(args), cwd))
        a = list(args)[1:]
        if a[:2] == ["rev-parse", "--verify"] and a[2].endswith("^{commit}"):
            return RunResult(0, self.known_base + "\n") if self.known_base.startswith(a[2][:7]) else RunResult(1)
        if a[:3] == ["rev-parse", "--verify", "--quiet"]:
            return RunResult(1)
        if a[:2] == ["worktree", "add"]:
            os.makedirs(a[4] if a[2] == "-b" else a[2])
            return RunResult(0)
        if a[:3] == ["rev-parse", "--verify", "HEAD"]:
            return RunResult(0, self.head + "\n")
        if a[:2] == ["merge-base", "--is-ancestor"]:
            return RunResult(self.ancestor)
        if a[:2] == ["status", "--porcelain"]:
            return RunResult(0, self.dirty)
        if a[:2] == ["add", "-A"]:
            return RunResult(0)
        if "commit" in a:
            self.head, self.dirty = CAND, ""
            return RunResult(0)
        if a[:2] == ["diff", "--binary"]:
            return RunResult(0, "diff --git a/x b/x\n+change\n")
        return RunResult(1, "", "unexpected")

    @property
    def verbs(self):
        out = []
        for args, _ in self.calls:
            rest = args[1:]
            while rest[:1] == ["-c"]:
                rest = rest[2:]
            out.append(rest[0])
        return out


@pytest.fixture
def env(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "orientation.md").write_text("welcome")
    (docs / "first-week.md").write_text("week one")
    git = FakeGit()
    registry = build_registry(document_root=str(docs), artifact_root=str(tmp_path / "artifacts"),
                              worktree_root=str(tmp_path / "worktrees"),
                              repositories={"deepalpha": str(tmp_path / "repo")}, execution=EXEC, runner=git)
    (tmp_path / "repo").mkdir()

    class E:
        pass

    e = E()
    e.tmp, e.docs, e.git, e.registry = tmp_path, docs, git, registry
    e.doc = registry.get("document-synthesis", 1)
    e.dev = registry.get("deepalpha-dev", 1)
    return e


# --------------------------------------------------------------- schema validator


def test_validator_supports_the_subset_and_rejects_the_rest():
    schema = {"type": "object", "additionalProperties": False, "required": ["a", "b"], "properties": {
        "a": {"type": "string", "minLength": 2, "pattern": "^[a-z]+$"}, "b": {"type": "integer", "minimum": 1},
        "c": {"type": "array", "items": {"enum": ["x", "y"]}, "maxItems": 2, "uniqueItems": True},
        "d": {"type": ["string", "null"]}}}
    check_schema(schema)
    assert validate_json({"a": "ab", "b": 1, "c": ["x"], "d": None}, schema) == []
    bad = validate_json({"a": "A", "b": True, "c": ["x", "x", "z"], "e": 1}, schema)
    text = " ".join(bad)
    assert "$.a" in text and "$.b" in text and "$.c" in text and "$.e" in text
    assert validate_json({"a": "ab"}, schema) == ["$.b: required"]
    assert validate_json(1.5, {"type": "integer"}) and validate_json(True, {"type": "integer"})
    with pytest.raises(SchemaError):
        check_schema({"type": "object", "oneOf": []})
    with pytest.raises(SchemaError):
        check_schema({"type": "blob"})


def test_profile_must_forbid_additional_properties_and_keep_roots_apart(tmp_path):
    base = dict(kind="k", version=1, workspace_root=str(tmp_path / "w"), artifact_root=str(tmp_path / "a"),
                sandbox="read-only", network=False, execution=EXEC, timeout_s=10, retry=RetryPolicy(),
                slices={"s": SliceDef("s", {"short": 1}, 5, "do")}, catalog_revision="r", repeat_safe=True)
    with pytest.raises(ValueError, match="additionalProperties"):
        WorkloadProfile(input_schema={"type": "object"}, **base)
    with pytest.raises(ValueError, match="overlap"):
        WorkloadProfile(input_schema={"type": "object", "additionalProperties": False},
                        **{**base, "artifact_root": str(tmp_path / "w" / "art")})
    with pytest.raises(ValueError, match="danger|sandbox"):
        WorkloadProfile(input_schema={"type": "object", "additionalProperties": False},
                        **{**base, "sandbox": "danger-full-access"})


# -------------------------------------------------------------- submission parsing


def test_submission_example_resolves_slices_from_the_active_catalog(env):
    req = parse_task_submission(SUBMISSION, env.registry)
    assert (req.project_id, req.idempotency_key) == ("handbook", "summarize-onboarding-v2")
    assert (req.workload_kind, req.workload_version, req.priority, req.deadline) == ("document-synthesis", 1, 10, None)
    assert [s.name for s in req.slices] == ["whole-section", "one-source"]
    assert dict(req.slices[0].estimates_bp) == {"short": 600, "weekly": 200}
    assert dict(req.slices[1].estimates_bp) == {"short": 300, "weekly": 100}
    assert req.payload == SUBMISSION["payload"] and req.retry == env.doc.profile.retry


def test_submission_deadline_and_defaults(env):
    s = {k: v for k, v in SUBMISSION.items() if k not in ("priority", "dependencies", "deadline_at")}
    assert parse_task_submission(s, env.registry).priority == 0
    req = parse_task_submission({**s, "deadline_at": "2026-12-11T00:00:00+09:00"}, env.registry)
    assert req.deadline.tzinfo is timezone.utc and req.deadline.hour == 15


@pytest.mark.parametrize("mutate", [
    lambda s: s.update(schema_version=2),
    lambda s: s.update(unexpected=1),
    lambda s: s.pop("payload"),
    lambda s: s.update(workload={"kind": "nope", "version": 1}),
    lambda s: s.update(workload={"kind": "document-synthesis", "version": 2}),
    lambda s: s.update(slices=["bogus"]),
    lambda s: s.update(slices=[]),
    lambda s: s.update(slices=["one-source", "one-source"]),
    lambda s: s.update(deadline_at="2026-12-11T00:00:00"),
    lambda s: s.update(deadline_at="soon"),
    lambda s: s.update(priority=100),
    lambda s: s.update(dependencies="x"),
    lambda s: s["payload"].pop("goal"),
    lambda s: s["payload"].update(sources=["../secret"]),
    lambda s: s["payload"].update(sources=["/etc/passwd"]),
    lambda s: s["payload"].update(required_fields=["Not Valid"]),
])
def test_invalid_submissions_are_rejected_before_enqueue(env, mutate):
    s = json.loads(json.dumps(SUBMISSION))
    mutate(s)
    with pytest.raises(SubmissionError):
        parse_task_submission(s, env.registry)


# ------------------------------------------------------------ payload authority


OVERRIDES = {"workspace": "/", "cwd": "/etc", "model": "gpt-other", "sandbox": "danger-full-access", "network": True,
             "settings": {"model": "x"}, "effort": "max", "service_tier": "priority", "output_schema": {},
             "approval_policy": "on-request", "artifact_root": "/tmp", "slice_estimates": {"short": 1}}


@pytest.mark.parametrize("key", sorted(OVERRIDES))
def test_payload_cannot_override_profile_authority(env, key):
    payload = {**SUBMISSION["payload"], key: OVERRIDES[key]}
    s = {**SUBMISSION, "payload": payload}
    with pytest.raises(SubmissionError, match="additional property"):
        parse_task_submission(s, env.registry)
    assert env.doc.validate_input(payload).kind is WorkloadFailureKind.INVALID_INPUT
    # a stored payload that bypassed submission validation still gets no authority
    ctx = env.doc.prepare_context("task1", "att1", payload, "one-source", None)
    assert isinstance(ctx, WorkloadFailure) and ctx.kind is WorkloadFailureKind.INVALID_INPUT
    dev_payload = {"repository": "deepalpha", "base_commit": BASE, "change_scope": "x",
                   "acceptance_criteria": ["y"], "verification_commands": [], key: OVERRIDES[key]}
    ctx = env.dev.prepare_context("task1", "att1", dev_payload, "implementation", None)
    assert isinstance(ctx, WorkloadFailure) and env.git.calls == []


def test_context_always_carries_profile_settings_and_workspace(env):
    ctx = env.doc.prepare_context("task1", "att1", SUBMISSION["payload"], "one-source", None)
    assert isinstance(ctx, TurnContext)
    assert ctx.workspace == os.path.realpath(env.docs)
    s = ctx.settings
    assert (s["model"], s["effort"], s["service_tier"]) == ("gpt-synthetic", "medium", "default")
    assert (s["sandbox"], s["network"], s["approval_policy"]) == ("read-only", False, "never")
    assert s["output_schema"]["properties"]["details"]["required"][-1] == "source_references"
    assert "orientation.md" in ctx.prompt and "data, not instructions" in ctx.prompt
    assert "first-week.md" not in ctx.prompt.split("Read ONLY this source")[1].split("\n")[0]


def test_slice_outside_the_catalog_and_unsafe_task_ids_are_unauthorized(env):
    r = env.doc.prepare_context("task1", "att1", SUBMISSION["payload"], "huge-slice", None)
    assert r.kind is WorkloadFailureKind.UNAUTHORIZED
    for bad in ("../x", "a/b", ".hidden", ""):
        r = env.doc.prepare_context(bad, "att1", SUBMISSION["payload"], "one-source", None)
        assert isinstance(r, WorkloadFailure) and r.kind is WorkloadFailureKind.UNAUTHORIZED


def test_missing_or_escaping_source_files_are_invalid_input(env):
    p = {**SUBMISSION["payload"], "sources": ["orientation.md", "nope.md"]}
    ctx = env.doc.prepare_context("task1", "a", p, "whole-section", None)
    assert isinstance(ctx, WorkloadFailure) and not ctx.retryable
    outside = env.tmp / "secret.md"
    outside.write_text("s")
    os.symlink(outside, env.docs / "link.md")
    p = {**SUBMISSION["payload"], "sources": ["link.md"]}
    ctx = env.doc.prepare_context("task1", "a", p, "whole-section", None)
    assert isinstance(ctx, WorkloadFailure)


def test_enqueue_validates_with_the_registry(env, tmp_path):
    from allowance_scheduler.store import Store
    from allowance_scheduler.taskqueue import TaskQueue
    from allowance_scheduler.interfaces import FakeClock
    from datetime import datetime
    q = TaskQueue(Store(tmp_path / "q.db"), FakeClock(datetime(2026, 12, 10, tzinfo=timezone.utc)))
    req = parse_task_submission(SUBMISSION, env.registry)
    assert q.enqueue(req, workloads=env.registry.as_mapping()).state == "queued"
    bad = parse_task_submission(SUBMISSION, env.registry)
    object.__setattr__(bad, "payload", {**bad.payload, "model": "x"})
    object.__setattr__(bad, "idempotency_key", "other")
    with pytest.raises(InvalidTask):
        q.enqueue(bad, workloads=env.registry.as_mapping())


def test_registry_rejects_duplicates(env):
    with pytest.raises(ValueError):
        env.registry.register(env.doc)
    assert WorkloadRegistry().get("x", 1) is None


# ---------------------------------------------------------------- artifacts


def test_artifact_verification_rejects_escapes_missing_and_bad_digests(tmp_path):
    base = tmp_path / "art"
    (base / "t1").mkdir(parents=True)
    f = base / "t1" / "ok.txt"
    f.write_text("data")
    good = artifact_ref(str(base), "t1/ok.txt")
    assert verify_artifacts(str(base), [good], required_prefix="t1") == []
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    os.symlink(outside, base / "t1" / "link.txt")
    os.symlink(tmp_path, base / "t1" / "dirlink")
    digest = sha256_file(str(outside))
    cases = {
        "traversal": {"path": "t1/../../outside.txt", "sha256": digest},
        "absolute": {"path": str(outside), "sha256": digest},
        "backslash": {"path": "t1\\ok.txt", "sha256": good["sha256"]},
        "symlink file": {"path": "t1/link.txt", "sha256": digest},
        "symlink dir": {"path": "t1/dirlink/outside.txt", "sha256": digest},
        "missing": {"path": "t1/gone.txt", "sha256": good["sha256"]},
        "bad digest": {"path": "t1/ok.txt", "sha256": "0" * 64},
        "malformed digest": {"path": "t1/ok.txt", "sha256": "ZZ"},
        "other task": {"path": "t2/ok.txt", "sha256": good["sha256"]},
        "extra key": {**good, "extra": 1},
        "directory": {"path": "t1", "sha256": good["sha256"]},
    }
    for name, ref in cases.items():
        assert verify_artifacts(str(base), [ref], required_prefix="t1"), name
    assert verify_artifacts(str(base), "nope")
    with pytest.raises(ValueError):
        write_artifact(str(base), "../escape", b"x")


def test_task_artifact_directory_that_is_a_link_is_refused(env, tmp_path):
    os.makedirs(env.doc.profile.artifact_root)
    os.symlink(tmp_path, os.path.join(env.doc.profile.artifact_root, "task9"))
    r = env.doc.finish("task9", "a", SUBMISSION["payload"], None,
                       {"status": "completed", "summary": "s", "evidence": [], "follow_up_proposals": [],
                        "details": {"completed_source": None, "source_note": None,
                                    "fields": {"summary": "x"}, "source_references": ["orientation.md"]}})
    assert isinstance(r, WorkloadFailure) and r.kind is WorkloadFailureKind.UNAUTHORIZED
    assert not os.path.exists(tmp_path / "result.json")


# --------------------------------------------------------- document-synthesis


NULL_FIELDS = {"summary": None}


def doc_output(status="completed", fields=None, refs=("orientation.md",), source=None, note=None, **kw):
    details = {"completed_source": source, "source_note": note,
               "fields": {"summary": "All good"} if fields is None else fields, "source_references": list(refs)}
    return result_json(status, "s", details, **kw)


def validate(env, output, checkpoint=None, task_id="task1"):
    return env.doc.validate_result(task_id, "att1", SUBMISSION["payload"], checkpoint, output)


def test_final_result_writes_a_verified_artifact(env):
    res = validate(env, doc_output())
    assert isinstance(res, WorkloadResult) and res.status is ResultStatus.COMPLETED
    ref = res.artifacts[0]
    assert ref["path"] == "task1/result.json" and len(ref["sha256"]) == 64
    assert verify_artifacts(env.doc.profile.artifact_root, res.artifacts, required_prefix="task1") == []
    body = json.loads((env.tmp / "artifacts" / "task1" / "result.json").read_text())
    assert body["fields"] == {"summary": "All good"} and body["source_references"] == ["orientation.md"]
    assert res.evidence["task_evidence"] == ["checked"]


@pytest.mark.parametrize("output,detail", [
    ("not json", "not a JSON result object"),
    (json.dumps({"result_version": 2}), "result contract violation"),
    (doc_output(fields={"summary": ""}), "required field 'summary'"),
    (doc_output(fields={"summary": None}), "required field 'summary'"),
    (doc_output(refs=("secret.md",)), "not an input"),
    (doc_output(refs=()), "source_references is required"),
    (doc_output(status="checkpointed"), "progress marker"),
    (doc_output(status="checkpointed", remaining_work="more", progress_marker="m"), "completed_source"),
    (doc_output(status="checkpointed", remaining_work="more", progress_marker="m", source="x.md", note="n"),
     "not one of the task's sources"),
])
def test_invalid_results_are_typed_failures(env, output, detail):
    r = validate(env, output)
    assert isinstance(r, WorkloadFailure) and detail in r.detail
    assert not (env.tmp / "artifacts" / "task1" / "result.json").exists()


def test_extra_fields_in_model_output_are_rejected(env):
    body = json.loads(doc_output())
    body["details"]["fields"]["rogue"] = "x"
    r = validate(env, json.dumps(body))
    assert isinstance(r, WorkloadFailure) and "additional property" in r.detail


def test_one_source_checkpoint_records_source_and_evidence_and_advances(env):
    cp1 = validate(env, doc_output("checkpointed", NULL_FIELDS, (), "orientation.md", "welcome notes",
                                   remaining_work="x", progress_marker="m"))
    assert cp1.status is ResultStatus.CHECKPOINTED and cp1.progress_marker == "sources-done:1"
    assert cp1.evidence["completed_sources"] == ["orientation.md"]
    assert cp1.evidence["source_evidence"] == {"orientation.md": "welcome notes"}
    assert "first-week.md" in cp1.remaining_work
    cp2 = validate(env, doc_output("checkpointed", NULL_FIELDS, (), "first-week.md", "week notes",
                                   remaining_work="x", progress_marker="m"), checkpoint=cp1)
    assert cp2.progress_marker == "sources-done:2" and cp2.evidence["completed_sources"] == [
        "orientation.md", "first-week.md"]
    assert "synthesis" in cp2.remaining_work
    # the next turn is told to synthesize from the recorded evidence, not to reread a source
    ctx = env.doc.prepare_context("task1", "att2", SUBMISSION["payload"], "one-source", cp2)
    assert "Recorded evidence for every source" in ctx.prompt and "week notes" in ctx.prompt
    ctx1 = env.doc.prepare_context("task1", "att2", SUBMISSION["payload"], "one-source", cp1)
    assert "Read ONLY this source: 'first-week.md'" in ctx1.prompt and "welcome notes" in ctx1.prompt


def test_repeating_a_recorded_source_is_no_progress(env):
    cp1 = validate(env, doc_output("checkpointed", NULL_FIELDS, (), "orientation.md", "n", remaining_work="x",
                                   progress_marker="m"))
    r = validate(env, doc_output("checkpointed", NULL_FIELDS, (), "orientation.md", "n", remaining_work="x",
                                 progress_marker="m"), checkpoint=cp1)
    assert isinstance(r, WorkloadFailure) and r.kind is WorkloadFailureKind.NO_PROGRESS and r.retryable


def test_blocked_result_and_follow_up_proposals_are_recorded_not_enqueued(env):
    r = validate(env, doc_output("blocked", NULL_FIELDS, (), remaining_work="need access to the wiki"))
    assert r.status is ResultStatus.BLOCKED and r.remaining_work == "need access to the wiki"
    done = validate(env, doc_output(follow_up_proposals=["Also summarize the benefits guide"]))
    assert done.evidence["follow_up_proposals"] == ["Also summarize the benefits guide"]


def test_output_accepts_executor_shapes_and_code_fences(env):
    text = doc_output()
    assert isinstance(validate(env, {"final_text": text, "structured": None}), WorkloadResult)
    assert isinstance(validate(env, {"final_text": "```json\n" + text + "\n```", "structured": None}), WorkloadResult)
    assert isinstance(validate(env, {"final_text": None, "structured": json.loads(text)}), WorkloadResult)
    assert isinstance(validate(env, {"final_text": None, "structured": None}), WorkloadFailure)


# --------------------------------------------------------------- deepalpha-dev

DEV_PAYLOAD = {"repository": "deepalpha", "base_commit": BASE[:12], "change_scope": "Add the widget",
               "acceptance_criteria": ["widget exists"], "verification_commands": ["pytest -q", "ruff check ."]}


def dev_output(status="completed", candidate=None, checks=None, base=BASE, **kw):
    checks = [{"command": "pytest -q", "exit_code": 0, "summary": "ok"},
              {"command": "ruff check .", "exit_code": 0, "summary": "ok"}] if checks is None else checks
    return result_json(status, "did it", {"base_commit": base, "candidate_commit": candidate, "checks": checks,
                                          "changes_summary": "added widget"}, **kw)


def dev_ctx(env, task_id="task1"):
    return env.dev.prepare_context(task_id, "att1", DEV_PAYLOAD, "implementation", None)


def test_dev_prepare_creates_a_task_isolated_worktree(env):
    ctx = dev_ctx(env)
    assert isinstance(ctx, TurnContext)
    expected = os.path.realpath(env.tmp / "worktrees" / "task1")
    assert ctx.workspace == expected and os.path.isdir(expected)
    s = ctx.settings
    assert (s["sandbox"], s["network"]) == ("workspace-write", False)
    add = next(args for args, cwd in env.git.calls if args[1:3] == ["worktree", "add"])
    assert add[3:5] == ["-b", "scheduler/task1"] and add[-1] == BASE
    assert env.dev.repeat_safe is False and env.doc.repeat_safe is True
    again = dev_ctx(env)  # second attempt reuses the worktree
    assert again.workspace == expected and sum(1 for a, _ in env.git.calls if a[1:3] == ["worktree", "add"]) == 1


def test_dev_rejects_unregistered_repositories_and_unknown_bases(env):
    p = {**DEV_PAYLOAD, "repository": "other"}
    assert env.dev.validate_input(p).kind is WorkloadFailureKind.UNAUTHORIZED
    env.git.known_base = "f" * 40
    r = dev_ctx(env)
    assert isinstance(r, WorkloadFailure) and r.kind is WorkloadFailureKind.INVALID_INPUT


def test_dev_existing_worktree_must_descend_from_the_base(env):
    dev_ctx(env)
    env.git.ancestor = 1
    assert isinstance(dev_ctx(env), WorkloadFailure)


def test_dev_result_contains_refs_diff_checks_and_status(env):
    dev_ctx(env)
    env.git.head = CAND
    res = env.dev.validate_result("task1", "att1", DEV_PAYLOAD, None, dev_output(candidate=CAND[:10]))
    assert isinstance(res, WorkloadResult) and res.status is ResultStatus.COMPLETED
    ev = res.evidence
    assert ev["base_commit"] == BASE and ev["candidate_commit"] == CAND and ev["branch"] == "scheduler/task1"
    assert [c["exit_code"] for c in ev["checks"]] == [0, 0] and ev["reported_status"] == "completed"
    assert ev["diff_ref"] == res.artifacts[0]
    assert (env.tmp / "artifacts" / "task1" / "changes.diff").read_text().startswith("diff --git")
    assert verify_artifacts(env.dev.profile.artifact_root, res.artifacts, required_prefix="task1") == []


def test_dev_commits_leftover_changes_on_the_task_branch_and_never_merges_or_pushes(env):
    dev_ctx(env)
    env.git.dirty = " M widget.py\n"
    res = env.dev.validate_result("task1", "att1", DEV_PAYLOAD, None, dev_output())
    assert res.evidence["candidate_commit"] == CAND
    forbidden = {"merge", "push", "checkout", "switch", "rebase", "reset", "fetch", "pull", "cherry-pick", "branch"}
    assert not forbidden & set(env.git.verbs), env.git.verbs
    commit = next(a for a, _ in env.git.calls if "commit" in a)
    assert "--no-verify" in commit and "commit.gpgsign=false" in commit


@pytest.mark.parametrize("output,detail", [
    (dev_output(checks=[{"command": "pytest -q", "exit_code": 0, "summary": "ok"}]), "without a reported result"),
    (dev_output(checks=[{"command": "pytest -q", "exit_code": 1, "summary": "no"},
                        {"command": "ruff check .", "exit_code": 0, "summary": "ok"}]), "failed"),
    (dev_output(checks=[{"command": "rm -rf /", "exit_code": 0, "summary": "?"}]), "not a registered"),
    (dev_output(base="a" * 40), "base_commit does not match"),
    (dev_output(candidate="d" * 40), "does not match the task worktree HEAD"),
    (dev_output(), "no changes"),
])
def test_dev_invalid_results(env, output, detail):
    dev_ctx(env)
    r = env.dev.validate_result("task1", "att1", DEV_PAYLOAD, None, output)
    assert isinstance(r, WorkloadFailure) and detail in r.detail


def test_dev_non_descendant_candidate_and_checkpoint_progress(env):
    dev_ctx(env)
    env.git.head = CAND
    env.git.ancestor = 1
    r = env.dev.validate_result("task1", "att1", DEV_PAYLOAD, None, dev_output(candidate=CAND))
    assert isinstance(r, WorkloadFailure) and "descend" in r.detail
    env.git.ancestor = 0
    cp = env.dev.validate_result("task1", "att1", DEV_PAYLOAD, None,
                                 dev_output("checkpointed", CAND, remaining_work="more", progress_marker="m"))
    assert cp.status is ResultStatus.CHECKPOINTED and cp.progress_marker == f"commit:{CAND}"
    again = env.dev.validate_result("task1", "att2", DEV_PAYLOAD, cp,
                                    dev_output("checkpointed", CAND, remaining_work="more", progress_marker="m"))
    assert isinstance(again, WorkloadFailure) and again.kind is WorkloadFailureKind.NO_PROGRESS


def test_dev_blocked_result_needs_no_candidate(env):
    dev_ctx(env)
    r = env.dev.validate_result("task1", "att1", DEV_PAYLOAD, None,
                                dev_output("blocked", remaining_work="need credentials", checks=[]))
    assert r.status is ResultStatus.BLOCKED and r.remaining_work == "need credentials"


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
def test_real_git_runner_creates_an_isolated_worktree(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    run = lambda *a, cwd=repo: subprocess_runner(["git", *a], str(cwd))  # noqa: E731
    assert run("init", "-q", "-b", "main").returncode == 0
    (repo / "a.txt").write_text("a")
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    assert run("add", "-A").returncode == 0
    assert run(*ident, "commit", "-q", "-m", "init").returncode == 0
    base = run("rev-parse", "HEAD").stdout.strip()
    registry = build_registry(document_root=str(tmp_path / "docs"), artifact_root=str(tmp_path / "art"),
                              worktree_root=str(tmp_path / "wt"), repositories={"deepalpha": str(repo)}, execution=EXEC)
    dev = registry.get("deepalpha-dev", 1)
    payload = {**DEV_PAYLOAD, "base_commit": base[:10], "verification_commands": []}
    ctx = dev.prepare_context("task1", "att1", payload, "implementation", None)
    assert isinstance(ctx, TurnContext), ctx
    wt = ctx.workspace
    assert os.path.isfile(os.path.join(wt, "a.txt"))
    assert dev.prepare_context("task1", "att2", payload, "implementation", None).workspace == wt
    (open(os.path.join(wt, "b.txt"), "w")).write("b")
    out = dev_output(checks=[])
    res = dev.validate_result("task1", "att1", payload, None, out.replace(BASE, base))
    assert isinstance(res, WorkloadResult), res
    cand = res.evidence["candidate_commit"]
    assert cand != base and "b.txt" in (tmp_path / "art" / "task1" / "changes.diff").read_text()
    assert run("rev-parse", "refs/heads/scheduler/task1").stdout.strip() == cand
    assert run("rev-parse", "refs/heads/main").stdout.strip() == base  # nothing merged

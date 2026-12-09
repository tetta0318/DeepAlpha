"""P3.1: recorded (synthetic) transcripts replayed through InMemoryTransport."""

import json
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone

import pytest
from support.transcript import FIX, TranscriptPlayer

from allowance_scheduler.codex.appserver import AppServerClient, SendFailed
from support.in_memory_transport import InMemoryTransport
from allowance_scheduler.codex.executor import (
    ALLOWED_METHODS,
    FORBIDDEN_PREFIXES,
    CodexExecutor,
    ExecutorError,
    ExecutorPolicy,
    ForbiddenMethod,
    GuardedClient,
    check_live_gate,
    validate_settings,
)
from allowance_scheduler.codex.quota import CodexQuotaReader, QuotaMapping, compute_fingerprint, normalize_rate_limits
from allowance_scheduler.codex.contract import ContractStatus, ProfileStatus
from allowance_scheduler.interfaces import ExecutionProfile
from allowance_scheduler.interfaces import (
    DispatchOutcome,
    ExecutorHandle,
    FakeClock,
    QuotaFailureKind,
    QuotaObservation,
    QuotaReadFailure,
    TurnRequest,
    TurnStatus,
)

T_EPOCH = 1_800_000_000
T0 = datetime.fromtimestamp(T_EPOCH, tz=timezone.utc)
PROFILE = ExecutionProfile("gpt-synthetic", "medium", "default")
SETTINGS = {"model": "gpt-synthetic", "effort": "medium", "service_tier": "default", "sandbox": "read-only",
            "network": False, "approval_policy": "never"}
TH = "019b0000-0000-7000-8000-000000000001"
T1 = "019b0000-0000-7000-8000-0000000000a1"
T2 = "019b0000-0000-7000-8000-0000000000a2"
TOLD = "019b0000-0000-7000-8000-0000000000a0"
MAPPING = QuotaMapping("codex-0.163.0-r1", "codex", {"short": 300, "weekly": 10080})
FINGERPRINT = compute_fingerprint("Synthetic.User@example.com", "plus")


class Rig:
    def __init__(self, tmp_path, transcript, **policy):
        self.ws = os.path.realpath(tempfile.mkdtemp(dir=tmp_path))
        self.transport = InMemoryTransport()
        self.client = AppServerClient(self.transport)
        self.clock = FakeClock(T0)
        policy.setdefault("dispatch_timeout_s", 5.0)
        self.policy = ExecutorPolicy(workspace_roots=(self.ws,), profiles=(PROFILE,), **policy)
        self.player = TranscriptPlayer(self.transport, transcript, self.ws) if transcript else None
        self.ex = CodexExecutor(self.client, self.policy, clock=self.clock)

    def request(self, attempt="att1", settings=None, prompt="do the thing"):
        return TurnRequest(attempt, f"corr-{attempt}", prompt, SETTINGS if settings is None else settings, 0.0)

    def prepare(self, thread_id=None, attempt="att1"):
        return self.ex.prepare(attempt, self.ws, thread_id)

    def wait_state(self, handle, turn_id, status, timeout=3.0):
        deadline = time.monotonic() + timeout
        while True:
            st = self.ex.inspect(handle, turn_id)
            if st.status is status or time.monotonic() > deadline:
                return st
            time.sleep(0.005)

    def sent_methods(self):
        return [m.get("method") for m in self.transport.sent if "method" in m]

    def close(self):
        self.client.close()


@pytest.fixture
def rig(tmp_path):
    made = []

    def make(transcript, **policy):
        r = Rig(tmp_path, transcript, **policy)
        made.append(r)
        return r

    yield make
    for r in made:
        r.close()


# ------------------------------------------------------------------ quota reads


def reader(r):
    return CodexQuotaReader(r.client, MAPPING, r.clock, pinned_fingerprint=FINGERPRINT)


def test_transcript_valid_auth_and_multibucket_read(rig):
    r = rig("quota_valid_multibucket")
    obs = reader(r).read("scope", MAPPING.revision)
    r.player.join()
    assert isinstance(obs, QuotaObservation)
    assert obs.windows["short"].used_bp == 4200 and obs.windows["weekly"].used_bp == 1700
    assert obs.evidence["ordinary_usage_allowed"] is True and obs.evidence["bucket_source"] == "multi"


@pytest.mark.parametrize("name,kind", [("quota_missing_weekly", QuotaFailureKind.MISSING_WINDOW),
                                       ("quota_missing_scope", QuotaFailureKind.MAPPING_MISMATCH)])
def test_transcript_missing_window_or_scope(rig, name, kind):
    r = rig(name)
    res = reader(r).read("scope", MAPPING.revision)
    r.player.join()
    assert isinstance(res, QuotaReadFailure) and res.kind is kind


def test_transcript_changed_identity_stops_before_rate_limits(rig):
    r = rig("quota_changed_identity")
    res = reader(r).read("scope", MAPPING.revision)
    r.player.join()
    assert isinstance(res, QuotaReadFailure) and res.kind is QuotaFailureKind.IDENTITY_CHANGED
    assert "account/rateLimits/read" not in r.sent_methods()


def test_transcript_expired_window_is_not_assumed_recovered(rig):
    r = rig("quota_expired_window")
    obs = reader(r).read("scope", MAPPING.revision)
    r.player.join()
    short = obs.windows["short"]
    assert short.resets_at < obs.received_at and short.state.value == "active"


# ------------------------------------------------------------------- live gate


def verified_status():
    return ContractStatus("codex-cli 0.163.0", "d" * 64, "codex-0.163.0-r1", (ProfileStatus(PROFILE, True),),
                          True, True)


def fixture_obs(name, clock):
    doc = json.loads((FIX / f"{name}.json").read_text())
    return normalize_rate_limits(doc["response"], MAPPING, scope_id="s", requested_at=T0, received_at=T0,
                                 requested_mono=clock.monotonic(), received_mono=clock.monotonic())


def gate(r, observation, *, status=None, fingerprint=FINGERPRINT, version="codex-cli 0.163.0", digest="d" * 64):
    return check_live_gate(status or verified_status(), r.client, PROFILE, observed_version=version,
                           observed_schema_digest=digest, pinned_fingerprint=fingerprint, observation=observation,
                           clock=r.clock)


def test_gate_allows_only_with_everything_verified(rig):
    r = rig("gate_identity_ordinary_unknown")
    g = gate(r, fixture_obs("rate_limits_multi_bucket", r.clock))
    r.player.join()
    assert g.allowed and g.reasons == ()


@pytest.mark.parametrize("fixture,reason", [("rate_limits_ordinary_null", "ordinary_usage_unknown"),
                                            ("rate_limits_ordinary_false", "observation_unavailable")])
def test_gate_refuses_unknown_or_false_ordinary_usage(rig, fixture, reason):
    r = rig("gate_identity_ordinary_unknown")
    g = gate(r, fixture_obs(fixture, r.clock))
    r.player.join()
    assert not g.allowed and reason in g.reasons


def test_gate_refuses_stale_observation_and_changed_identity_and_unverified_contract(rig):
    r = rig("gate_identity_ordinary_unknown")
    obs = fixture_obs("rate_limits_multi_bucket", r.clock)
    r.clock.advance(300)
    g = gate(r, obs)
    r.player.join()
    assert "observation_stale" in g.reasons
    r2 = rig("gate_identity_ordinary_unknown")
    g2 = gate(r2, fixture_obs("rate_limits_multi_bucket", r2.clock), fingerprint="0" * 64, status=ContractStatus())
    r2.player.join()
    assert "identity_not_ok" in g2.reasons and "binary_unverified" in g2.reasons and not g2.allowed


def test_gate_refuses_without_a_pinned_identity(rig):
    r = rig("gate_identity_ordinary_unknown")
    g = gate(r, fixture_obs("rate_limits_multi_bucket", r.clock), fingerprint=None)
    r.player.join()
    assert "identity_not_ok" in g.reasons


# --------------------------------------------------------------------- allowlist


@pytest.mark.parametrize("method", [
    "account/rateLimitResetCredit/consume", "account/login/start", "account/login/cancel", "account/logout",
    "account/gatewayOAuth/login", "account/sendAddCreditsNudgeEmail", "command/exec", "config/value/write",
    "thread/shellCommand", "fs/writeFile", "plugin/install", "turn/steer", "thread/fork", "totally/unknown"])
def test_forbidden_methods_never_reach_the_wire(rig, method):
    r = rig(None)
    with pytest.raises(ForbiddenMethod):
        GuardedClient(r.client).request(method, {})
    with pytest.raises(ForbiddenMethod):
        GuardedClient(r.client).notify(method)
    assert r.transport.sent == []


def test_allowlist_has_no_forbidden_prefix_and_executor_uses_only_allowed_methods(rig):
    assert not [m for m in ALLOWED_METHODS if any(m.startswith(p) for p in FORBIDDEN_PREFIXES)]
    r = rig("turn_started_before_response")
    h = r.prepare()
    r.ex.dispatch(h, r.request())
    r.player.join()
    assert set(r.sent_methods()) <= ALLOWED_METHODS


def test_settings_outside_the_policy_are_refused_before_any_write(rig):
    r = rig("turn_started_before_response")
    h = r.prepare()
    sent_before = len(r.transport.sent)
    bad = [
        {**SETTINGS, "model": "gpt-unregistered"},
        {**SETTINGS, "sandbox": "danger-full-access"},
        {**SETTINGS, "network": True},
        {**SETTINGS, "approval_policy": "on-request"},
        {**SETTINGS, "cwd": "/etc"},
        {**SETTINGS, "effort": "max"},
        {**SETTINGS, "service_tier": "priority"},
        {"model": "gpt-synthetic"},
    ]
    for settings in bad:
        assert r.ex.dispatch(h, r.request(settings=settings)).outcome is DispatchOutcome.UNSENT
    assert len(r.transport.sent) == sent_before
    r.client.close()


def test_validate_settings_rejects_unknown_keys_and_bad_schema():
    p = ExecutorPolicy(workspace_roots=("/tmp",), profiles=(PROFILE,))
    with pytest.raises(ExecutorError):
        validate_settings({**SETTINGS, "extra": 1}, p)
    with pytest.raises(ExecutorError):
        validate_settings({**SETTINGS, "output_schema": "not-an-object"}, p)
    assert validate_settings({**SETTINGS, "output_schema": {"type": "object"}}, p).output_schema == {"type": "object"}
    with pytest.raises(ValueError):
        ExecutorPolicy(workspace_roots=("/tmp",), profiles=(PROFILE,), allowed_sandboxes=("danger-full-access",))


def test_prepare_refuses_a_workspace_outside_the_authorized_roots(rig, tmp_path):
    r = rig(None)
    with pytest.raises(ExecutorError):
        r.ex.prepare("a", str(tmp_path), None)
    with pytest.raises(ExecutorError):
        r.ex.prepare("a", os.path.join(r.ws, "..", "elsewhere"), None)
    assert r.transport.sent == []


# --------------------------------------------------------------- turn lifecycle


def test_prepare_starts_a_thread_without_a_model_turn(rig):
    r = rig("turn_started_before_response")
    h = r.prepare()
    start = r.transport.sent[0]
    assert start["method"] == "thread/start" and h.thread_id == TH
    p = start["params"]
    assert p["cwd"] == r.ws and p["sandbox"] == "read-only" and p["approvalPolicy"] == "never"
    assert p["model"] == "gpt-synthetic" and p["ephemeral"] is False
    assert h.data["known_turn_ids"] == [] and h.data["history_reliable"] is True
    assert "turn/start" not in r.sent_methods()
    r.client.close()


def test_started_before_response_duplicates_and_unrelated_events(rig):
    r = rig("turn_started_before_response")
    h = r.prepare()
    res = r.ex.dispatch(h, r.request())
    assert res.outcome is DispatchOutcome.ACCEPTED and res.turn_id == T1
    sent = r.transport.sent[-1]
    assert sent["method"] == "turn/start"
    p = sent["params"]
    assert p["threadId"] == TH and p["model"] == "gpt-synthetic" and p["effort"] == "medium"
    assert p["serviceTierForTurn"] == "default" and p["approvalPolicy"] == "never"
    assert p["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}
    assert p["clientUserMessageId"] == "corr-att1" and p["cwd"] == r.ws
    st = r.wait_state(h, T1, TurnStatus.COMPLETED)
    r.player.join()
    assert st.status is TurnStatus.COMPLETED and st.turn_id == T1
    assert st.output["structured"]["status"] == "completed" and st.output["agent_message_count"] == 1
    assert r.ex.tracker.get(TH, T1).duplicate_terminals == 1
    # same answer again (idempotent), and the unrelated thread's failure did not leak in
    assert r.ex.inspect(h, T1).status is TurnStatus.COMPLETED


def test_response_before_started_is_equally_accepted(rig):
    r = rig("turn_response_then_started")
    h = r.prepare()
    assert r.ex.dispatch(h, r.request()).outcome is DispatchOutcome.ACCEPTED
    assert r.wait_state(h, T1, TurnStatus.COMPLETED).status is TurnStatus.COMPLETED


def test_structured_failure_turn(rig):
    r = rig("turn_failed_usage_limit")
    h = r.prepare()
    assert r.ex.dispatch(h, r.request()).outcome is DispatchOutcome.ACCEPTED
    st = r.wait_state(h, T1, TurnStatus.FAILED)
    assert st.status is TurnStatus.FAILED and "usageLimitExceeded" in st.detail


def test_workspace_write_policy_limits_writable_roots_to_the_workspace(rig):
    r = rig("turn_started_before_response", allowed_sandboxes=("workspace-write",))
    h = r.prepare()
    r.ex.dispatch(h, r.request(settings={**SETTINGS, "sandbox": "workspace-write"}))
    assert r.transport.sent[-1]["params"]["sandboxPolicy"] == {
        "type": "workspaceWrite", "writableRoots": [r.ws], "networkAccess": False, "excludeSlashTmp": True,
        "excludeTmpdirEnvVar": True}
    r.client.close()


def test_usage_limit_rejection_carries_a_trusted_retry(rig):
    r = rig("turn_start_rejected_usage_limit")
    h = r.prepare()
    res = r.ex.dispatch(h, r.request())
    r.player.join()
    assert res.outcome is DispatchOutcome.REJECTED and res.retry_at == T0 + timedelta(hours=1)
    assert "usage_limit" in res.detail


def test_invalid_params_is_a_definite_rejection_and_internal_error_is_not(rig):
    r = rig("turn_start_rejected_invalid_params")
    res = r.ex.dispatch(r.prepare(), r.request())
    assert res.outcome is DispatchOutcome.REJECTED and res.retry_at is None
    r2 = rig("turn_start_internal_error")
    res2 = r2.ex.dispatch(r2.prepare(), r2.request())
    assert res2.outcome is DispatchOutcome.UNKNOWN


def test_failure_before_the_write_is_unsent(rig):
    r = rig("turn_started_before_response")
    h = r.prepare()
    r.client.close()
    res = r.ex.dispatch(h, r.request())
    assert res.outcome is DispatchOutcome.UNSENT
    with pytest.raises(SendFailed):
        r.client.request("account/read")


def test_oversized_prompt_is_unsent_without_a_write(rig):
    r = rig("turn_started_before_response", max_prompt_bytes=10)
    h = r.prepare()
    n = len(r.transport.sent)
    assert r.ex.dispatch(h, r.request(prompt="x" * 100)).outcome is DispatchOutcome.UNSENT
    assert len(r.transport.sent) == n
    r.client.close()


def test_disconnect_during_dispatch_is_unknown(rig):
    r = rig("disconnect_during_dispatch")
    h = r.prepare()
    res = r.ex.dispatch(h, r.request())
    r.player.join()
    assert res.outcome is DispatchOutcome.UNKNOWN
    assert r.ex.inspect(h, None).status is TurnStatus.UNKNOWN  # closed client: nothing observable


def test_timeout_with_correlated_started_notification_is_accepted(rig):
    r = rig("dispatch_timeout_with_started", dispatch_timeout_s=0.3)
    h = r.prepare()
    res = r.ex.dispatch(h, r.request())
    assert res.outcome is DispatchOutcome.ACCEPTED and res.turn_id == T2


def test_silent_timeout_is_unknown(rig):
    r = rig("dispatch_timeout_silent", dispatch_timeout_s=0.2)
    res = r.ex.dispatch(r.prepare(), r.request())
    assert res.outcome is DispatchOutcome.UNKNOWN


def test_interruption_flow_ack_is_not_terminal(rig):
    r = rig("interrupt_flow")
    h = r.prepare()
    res = r.ex.dispatch(h, r.request())
    assert r.ex.inspect(h, res.turn_id).status is TurnStatus.RUNNING
    r.ex.interrupt(h, res.turn_id)
    r.player.join()
    interrupt = r.transport.sent[-1]
    assert interrupt["method"] == "turn/interrupt" and interrupt["params"] == {"threadId": TH, "turnId": T1}
    assert r.ex.inspect(h, res.turn_id).status is TurnStatus.RUNNING
    r.transport.feed({"method": "turn/completed", "params": {"threadId": TH, "turn": {
        "id": T1, "items": [], "status": "interrupted", "error": None}}})
    assert r.wait_state(h, res.turn_id, TurnStatus.INTERRUPTED).status is TurnStatus.INTERRUPTED


def test_conflicting_terminal_notifications_are_unknown(rig):
    r = rig("conflicting_terminals")
    h = r.prepare()
    res = r.ex.dispatch(h, r.request())
    r.player.join()
    deadline = time.monotonic() + 3
    while not r.ex.tracker.get(TH, T1).conflict and time.monotonic() < deadline:
        time.sleep(0.005)
    assert r.ex.inspect(h, res.turn_id).status is TurnStatus.UNKNOWN


# ---------------------------------------------------------------------- approvals


def test_approval_requests_are_declined_and_never_escalated(rig):
    r = rig("approval_requests_declined")
    h = r.prepare()
    r.ex.dispatch(h, r.request())
    r.player.join()
    assert r.client.handled_requests.count("item/commandExecution/requestApproval") == 1
    assert r.client.declined_requests == ["account/chatgptAuthTokens/refresh"]
    assert [e["decision"] for e in r.ex.approval_log] == ["decline", "declined", "unanswered", "decline", "decline"]
    assert "rm -rf" not in json.dumps(r.ex.approval_log)


def test_only_profile_registered_exact_commands_are_accepted_inside_the_workspace(rig):
    r = rig("approval_allowed_command", allowed_commands=frozenset({"pytest -q"}))
    h = r.prepare()
    r.ex.dispatch(h, r.request())
    r.player.join()
    assert [e["decision"] for e in r.ex.approval_log] == ["accept", "decline", "decline"]


def test_default_client_still_declines_server_requests(rig):
    r = rig(None)
    r.client.set_server_request_handler(None)
    r.transport.feed({"id": 5, "method": "item/commandExecution/requestApproval", "params": {}})
    sent = r.transport.wait_sent(1)
    assert sent[0]["id"] == 5 and "error" in sent[0]
    # a handler that raises fails closed
    r.client.set_server_request_handler(lambda m, p: 1 / 0)
    r.transport.feed({"id": 6, "method": "item/commandExecution/requestApproval", "params": {}})
    assert "error" in r.transport.wait_sent(2)[1]


# ------------------------------------------------------------------------ history


def test_resume_pages_history_into_a_baseline(rig):
    r = rig("resume_with_history")
    h = r.prepare(thread_id=TH)
    r.player.wait_s = 5
    assert h.data["known_turn_ids"] == [T1, TOLD] and h.data["history_reliable"] is True
    resume = r.transport.sent[0]
    assert resume["method"] == "thread/resume" and resume["params"]["threadId"] == TH
    assert resume["params"]["excludeTurns"] is True
    assert r.ex.dispatch(h, r.request()).turn_id == T2
    r.player.join()


def test_unreliable_baseline_makes_unfound_turns_unknown_not_missing(rig):
    r = rig("resume_history_unreliable")
    h = r.prepare(thread_id=TH)
    r.player.join()
    assert h.data["history_reliable"] is False


def test_history_gives_terminal_state_after_a_restart(rig):
    r = rig("history_completed_no_cache")
    st = r.ex.inspect(handle_for(r), T1)
    r.player.join()
    assert st.status is TurnStatus.COMPLETED and st.output["structured"]["status"] == "completed"


def handle_for(r, known=(TOLD,), reliable=True):
    return ExecutorHandle("att1", TH, r.ws, {"known_turn_ids": list(known), "history_reliable": reliable})


def test_history_running_only_when_the_thread_is_observably_active(rig):
    r = rig("history_in_progress_active")
    assert r.ex.inspect(handle_for(r), T1).status is TurnStatus.RUNNING
    r.player.join()
    r2 = rig("history_in_progress_not_loaded")
    assert r2.ex.inspect(handle_for(r2), T1).status is TurnStatus.UNKNOWN
    r2.player.join()


def test_history_without_a_new_turn_is_not_found_only_with_a_reliable_baseline(rig):
    r = rig("history_no_new_turn")
    assert r.ex.inspect(handle_for(r), None).status is TurnStatus.NOT_FOUND
    r.player.join()
    r2 = rig("history_no_new_turn")
    assert r2.ex.inspect(handle_for(r2, reliable=False), None).status is TurnStatus.UNKNOWN


def test_history_failed_turn(rig):
    r = rig("history_failed")
    st = r.ex.inspect(handle_for(r), T1)
    assert st.status is TurnStatus.FAILED and "boom" in st.detail


def test_history_unavailable_is_unknown(rig):
    r = rig("resume_history_unreliable")
    r.prepare(thread_id=TH)
    r.player.join()
    r.transport.feed_eof()  # no more scripted replies: the server goes away
    time.sleep(0.05)
    assert r.ex.inspect(handle_for(r), T1).status is TurnStatus.UNKNOWN


def test_dispatch_guard_refuses_before_any_write(tmp_path):
    ws = os.path.realpath(tempfile.mkdtemp(dir=tmp_path))
    transport = InMemoryTransport()
    client = AppServerClient(transport)
    policy = ExecutorPolicy(workspace_roots=(ws,), profiles=(PROFILE,))
    handle = ExecutorHandle("a", TH, ws, {})
    request = TurnRequest("a", "c", "p", SETTINGS, 0.0)
    ex = CodexExecutor(client, policy, dispatch_guard=lambda: "ordinary_usage_not_allowed")
    res = ex.dispatch(handle, request)
    assert res.outcome is DispatchOutcome.UNSENT and "ordinary_usage_not_allowed" in res.detail
    boom = CodexExecutor(AppServerClient(InMemoryTransport()), policy, dispatch_guard=lambda: 1 / 0)
    assert boom.dispatch(handle, request).outcome is DispatchOutcome.UNSENT
    assert transport.sent == []
    client.close()

import json
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from allowance_scheduler.codex.appserver import AppServerClient
from support.in_memory_transport import InMemoryTransport
from allowance_scheduler.codex.quota import (
    AccountIdentity,
    CodexQuotaReader,
    QuotaMapping,
    check_identity,
    compute_fingerprint,
    normalize_rate_limits,
)
from allowance_scheduler.epoch import EpochId
from allowance_scheduler.interfaces import (
    FakeClock,
    QuotaFailureKind as K,
    QuotaObservation,
    QuotaReadFailure,
    WindowState,
)

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "codex"
T = 1_800_000_000
RECEIVED = datetime.fromtimestamp(T, tz=timezone.utc)


def load(name):
    return json.loads((FIX / f"{name}.json").read_text())


def mapping(**kw):
    base = dict(revision="rev-test", limit_id="codex", windows={"short": 300, "weekly": 10080})
    base.update(kw)
    return QuotaMapping(**base)


def norm(name, **kw):
    doc = load(name)
    return normalize_rate_limits(
        doc["response"], kw.pop("mapping", mapping()), scope_id="scope",
        requested_at=RECEIVED - timedelta(seconds=1), received_at=RECEIVED,
        requested_mono=10.0, received_mono=11.0, observation_id="obs-1")


def assert_fail(result, kind):
    assert isinstance(result, QuotaReadFailure), result
    assert result.kind is kind


def test_fixtures_are_marked_synthetic():
    files = list(FIX.glob("*.json"))
    assert len(files) >= 25
    for f in files:
        doc = json.loads(f.read_text())
        assert doc["_synthetic"] is True and "SYNTHETIC" in doc["_note"]


def test_multi_bucket_normalizes_with_exact_decimals():
    obs = norm("rate_limits_multi_bucket")
    assert isinstance(obs, QuotaObservation)
    assert obs.mapping_revision == "rev-test" and obs.scope_id == "scope"
    short, weekly = obs.windows["short"], obs.windows["weekly"]
    assert short.used_percent == Decimal(42) and short.used_bp == 4200
    assert weekly.used_percent == Decimal(17) and weekly.used_bp == 1700
    assert short.duration_mins == 300 and short.state is WindowState.ACTIVE
    assert short.epoch_id == EpochId("codex", 300, T + 3600)
    assert weekly.epoch_id == EpochId("codex", 10080, T + 3 * 86400)
    assert short.resets_at == datetime.fromtimestamp(T + 3600, tz=timezone.utc)
    assert obs.evidence["usage_precision_bp"] == 100
    assert obs.evidence["bucket_source"] == "multi"
    assert obs.evidence["ordinary_usage_allowed"] is True


def test_slot_order_is_irrelevant():
    a = norm("rate_limits_multi_bucket")
    b = norm("rate_limits_slots_swapped")
    assert a.windows == b.windows


def test_compat_view_requires_verification_flag_and_exact_id():
    assert_fail(norm("rate_limits_compat_only"), K.MAPPING_MISMATCH)  # flag defaults to False
    ok = norm("rate_limits_compat_only", mapping=mapping(compat_view_allowed_for_id=True))
    assert isinstance(ok, QuotaObservation) and ok.evidence["bucket_source"] == "compat"
    for name in ("rate_limits_compat_other_id", "rate_limits_compat_null_id"):
        assert_fail(norm(name, mapping=mapping(compat_view_allowed_for_id=True)), K.MAPPING_MISMATCH)


def test_map_without_expected_bucket_is_mismatch_even_if_compat_matches():
    assert_fail(norm("rate_limits_map_without_bucket", mapping=mapping(compat_view_allowed_for_id=True)),
                K.MAPPING_MISMATCH)


def test_missing_weekly_is_missing_window():
    assert_fail(norm("rate_limits_missing_weekly"), K.MISSING_WINDOW)


def test_duplicate_durations_are_mismatch():
    assert_fail(norm("rate_limits_duplicate_durations"), K.MAPPING_MISMATCH)


@pytest.mark.parametrize("name", [
    "rate_limits_invalid_percent", "rate_limits_negative_percent", "rate_limits_float_percent",
    "rate_limits_bool_percent", "rate_limits_null_duration", "rate_limits_negative_duration",
    "rate_limits_missing_reset",
])
def test_invalid_values(name):
    assert_fail(norm(name), K.INVALID_VALUE)


def test_unsupported_shape():
    assert_fail(norm("rate_limits_unsupported_shape"), K.UNSUPPORTED)
    assert_fail(normalize_rate_limits("x", mapping(), scope_id="s", requested_at=RECEIVED, received_at=RECEIVED,
                                      requested_mono=0, received_mono=0), K.UNSUPPORTED)


def test_reached_and_ordinary_false_are_insufficient_allowance():
    assert_fail(norm("rate_limits_reached"), K.INSUFFICIENT_ALLOWANCE)
    assert_fail(norm("rate_limits_ordinary_false"), K.INSUFFICIENT_ALLOWANCE)


def test_ordinary_null_is_recorded_not_assumed_allowed():
    obs = norm("rate_limits_ordinary_null")
    assert isinstance(obs, QuotaObservation)
    assert obs.evidence["ordinary_usage_allowed"] is None


def test_expired_window_stays_active_unless_idle_rule_verified():
    obs = norm("rate_limits_expired_reset")
    short = obs.windows["short"]
    assert short.state is WindowState.ACTIVE and short.used_bp == 8800
    assert short.resets_at < obs.received_at and short.epoch_id is not None
    idle = norm("rate_limits_expired_reset", mapping=mapping(idle_rule_verified=True)).windows["short"]
    assert idle.state is WindowState.IDLE and idle.resets_at is None and idle.epoch_id is None
    assert idle.used_bp == 0
    assert norm("rate_limits_expired_reset", mapping=mapping(idle_rule_verified=True)).windows["weekly"].state \
        is WindowState.ACTIVE


def test_reset_equal_to_receipt_counts_as_expired():
    doc = load("rate_limits_multi_bucket")
    doc["response"]["rateLimitsByLimitId"]["codex"]["primary"]["resetsAt"] = T
    obs = normalize_rate_limits(doc["response"], mapping(idle_rule_verified=True), scope_id="s",
                                requested_at=RECEIVED, received_at=RECEIVED, requested_mono=0, received_mono=0)
    assert obs.windows["short"].state is WindowState.IDLE


def test_credits_kept_as_booleans_only():
    obs = norm("rate_limits_credits_present")
    assert obs.credits == {"has_credits": True, "unlimited": False, "balance_present": True}
    text = json.dumps([obs.credits, dict(obs.evidence)])
    assert "12.50" not in text and "acct_" not in text


def test_mapping_validation():
    with pytest.raises(ValueError):
        QuotaMapping("r", "codex", {})
    with pytest.raises(ValueError):
        QuotaMapping("r", "codex", {"a": 300, "b": 300})
    with pytest.raises(ValueError):
        QuotaMapping("r", "codex", {"a": 0})


# ----------------------------------------------------------------- identity

KW = dict(scope_id="s", requested_at=RECEIVED, received_at=RECEIVED)


def pinned():
    return compute_fingerprint("synthetic.user@example.com", "plus")


def test_identity_ok_and_email_never_stored():
    ident = check_identity(load("account_chatgpt")["response"], pinned(), **KW)
    assert isinstance(ident, AccountIdentity) and ident.fingerprint == pinned()  # case-normalized email
    assert "example.com" not in repr(ident) and "synthetic" not in repr(ident).lower()
    assert len(ident.fingerprint) == 64


def test_identity_changed_email_or_plan():
    for name in ("account_changed_identity", "account_changed_plan"):
        assert_fail(check_identity(load(name)["response"], pinned(), **KW), K.IDENTITY_CHANGED)


@pytest.mark.parametrize("name", ["account_apikey", "account_bedrock", "account_null"])
def test_non_chatgpt_accounts_are_auth_failures(name):
    assert_fail(check_identity(load(name)["response"], pinned(), **KW), K.AUTH)


def test_identity_unpinned_returns_identity_and_failure_detail_has_no_email():
    assert isinstance(check_identity(load("account_chatgpt")["response"], None, **KW), AccountIdentity)
    failure = check_identity(load("account_changed_identity")["response"], pinned(), **KW)
    assert "other.user" not in failure.detail and "example.com" not in failure.detail


def test_identity_missing_email_is_unsupported():
    resp = {"account": {"type": "chatgpt", "email": None, "planType": "plus"}, "requiresOpenaiAuth": True}
    assert_fail(check_identity(resp, None, **KW), K.UNSUPPORTED)


# ------------------------------------------------------------------- reader


class Harness:
    def __init__(self, pinned_fp=None, **mapping_kw):
        self.transport = InMemoryTransport()
        self.client = AppServerClient(self.transport)
        self.clock = FakeClock(RECEIVED)
        self.reader = CodexQuotaReader(self.client, mapping(**mapping_kw), self.clock, pinned_fingerprint=pinned_fp,
                                       timeout=0.5, observation_id_factory=lambda: "obs-x")

    def read(self, *replies, revision="rev-test"):
        """Answer successive requests with `replies`: ("result", x) | ("error", e) | ("silence", None)."""
        box = {}
        thread = threading.Thread(target=lambda: box.update(r=self.reader.read("scope", revision)))
        thread.start()
        for i, (kind, payload) in enumerate(replies, start=1):
            sent = self.transport.wait_sent(i)
            if kind == "silence":
                continue
            if kind == "eof":
                self.transport.feed_eof()
                continue
            self.clock.advance(2)
            self.transport.feed({"id": sent[i - 1]["id"], kind: payload})
        thread.join(5)
        self.client.close()
        return box["r"]


def test_reader_success_records_times():
    h = Harness()
    result = h.read(("result", load("rate_limits_multi_bucket")["response"]))
    assert isinstance(result, QuotaObservation) and result.observation_id == "obs-x"
    assert result.received_at - result.requested_at == timedelta(seconds=2)
    assert result.received_mono - result.requested_mono == 2
    assert [m["method"] for m in h.transport.sent] == ["account/rateLimits/read"]


def test_reader_checks_identity_first_when_pinned():
    h = Harness(pinned_fp=pinned())
    result = h.read(("result", load("account_chatgpt")["response"]),
                    ("result", load("rate_limits_multi_bucket")["response"]))
    assert isinstance(result, QuotaObservation)
    assert [m["method"] for m in h.transport.sent] == ["account/read", "account/rateLimits/read"]
    h2 = Harness(pinned_fp=pinned())
    assert_fail(h2.read(("result", load("account_changed_identity")["response"])), K.IDENTITY_CHANGED)
    assert [m["method"] for m in h2.transport.sent] == ["account/read"]


def test_reader_revision_mismatch_is_unsupported():
    assert_fail(Harness().read(revision="other"), K.UNSUPPORTED)


def test_reader_timeout_and_close_are_transport_failures():
    assert_fail(Harness().read(("silence", None)), K.TRANSPORT)
    assert_fail(Harness().read(("eof", None)), K.TRANSPORT)


def test_reader_classifies_rpc_errors_and_retry_deadline():
    def err(code, message, data=None):
        e = {"code": code, "message": message}
        if data is not None:
            e["data"] = data
        return ("error", e)

    r = Harness().read(err(-32000, "rate limit exceeded", {"httpStatus": 429, "retryAfterSeconds": 90}))
    assert_fail(r, K.RATE_LIMITED)
    assert r.retry_at == RECEIVED + timedelta(seconds=2 + 90)
    r = Harness().read(err(-32000, "Too many requests, retry in 5 minutes"))
    assert_fail(r, K.RATE_LIMITED) and r.retry_at is None  # message text is never a trusted deadline
    assert_fail(Harness().read(err(401, "Unauthorized")), K.AUTH)
    assert_fail(Harness().read(err(-32000, "usage limit reached")), K.INSUFFICIENT_ALLOWANCE)
    assert_fail(Harness().read(err(-32601, "method not found")), K.UNSUPPORTED)
    assert_fail(Harness().read(err(-32000, "boom")), K.BLOCKING_ERROR)


def test_reader_failure_detail_is_redacted():
    r = Harness().read(("error", {"code": -32000, "message": "failed for synthetic.user@example.com at /Users/x/y"}))
    assert "example.com" not in r.detail and "/Users" not in r.detail

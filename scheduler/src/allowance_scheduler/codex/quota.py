"""Normalize Codex App Server usage data into scheduler quota types.

Inputs are `GetAccountRateLimitsResponse` and `GetAccountResponse` payloads
(schema of codex-cli 0.163.0). Outputs are `QuotaObservation` or a typed
`QuotaReadFailure`; nothing here guesses.

Rules and decisions (see also scheduler/docs/00-codex-contract.md):
- Bucket: `rateLimitsByLimitId[limit_id]` when the map is present. A present map
  without the expected bucket is MAPPING_MISMATCH. When the map is absent/null the
  compat `rateLimits` is used only if `mapping.compat_view_allowed_for_id` is True
  (verified) AND its `limitId` equals the expected id exactly; otherwise
  MAPPING_MISMATCH.
- Blocking: `rateLimitReachedType` set on the selected bucket, or top-level
  `ordinaryUsageAllowed` is False, yields INSUFFICIENT_ALLOWANCE (the provider
  says included usage is exhausted or blocked). BLOCKING_ERROR is reserved for
  unclassified blocking RPC errors in the reader. `ordinaryUsageAllowed` null
  ("unknown") is not a failure here but is NOT treated as allowed: it is exposed
  as `observation.evidence["ordinary_usage_allowed"] is None` so the included-only
  gate refuses.
- Windows are matched by `windowDurationMins` regardless of primary/secondary.
  Zero matches for a required key is MISSING_WINDOW (absent never means unused);
  more than one is MAPPING_MISMATCH. Every present window must have a positive
  integer duration, else INVALID_VALUE. Matched windows need `usedPercent` an
  integer in [0, 100] (bool and floats rejected) and a positive integer
  `resetsAt`, else INVALID_VALUE.
- Expired window (`resetsAt <= received_at`): if `idle_rule_verified`, emit IDLE
  with used 0, resets_at None, epoch_id None. Otherwise keep it ACTIVE (with its
  past reset and epoch id) so the policy layer sees a stale reset and demands a
  refresh instead of assuming recovery.
- Epoch id is `f"{limit_id}|{duration}|{resetsAt}"`.
- Precision: `usedPercent` is an int32, so reported precision is 100 bp.
- Credits are kept as booleans only (has_credits, unlimited, balance_present);
  balances and account ids are never copied.
Public: CodexQuotaReader, normalize_rate_limits, check_identity. Imports codex, interfaces and epoch only.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Callable, Mapping

from .appserver import AppServerClient, AppServerError, RpcError, RpcTimeout, TransportClosed
from ..epoch import EpochId
from ..interfaces import (
    Clock,
    QuotaFailureKind,
    QuotaObservation,
    QuotaReadFailure,
    QuotaReadResult,
    WindowReading,
    WindowState,
    percent_to_bp_ceil,
)
from .protocol import (
    Credits,
    ErrorData,
    ProtocolFailure,
    RateLimitWindow,
    parse_account_read,
    parse_credits,
    parse_error_data,
    parse_rate_limits_read,
)
from .sanitize import redact_text

USAGE_PRECISION_BP = 100


@dataclass(frozen=True)
class QuotaMapping:
    revision: str
    limit_id: str
    windows: Mapping[str, int]  # scheduler key -> verified windowDurationMins
    idle_rule_verified: bool = False
    compat_view_allowed_for_id: bool = False

    def __post_init__(self) -> None:
        if not self.windows:
            raise ValueError("mapping needs at least one window")
        durations = list(self.windows.values())
        for key, duration in self.windows.items():
            if not isinstance(duration, int) or isinstance(duration, bool) or duration <= 0:
                raise ValueError(f"window {key!r} needs a positive integer duration")
        if len(set(durations)) != len(durations):
            raise ValueError("window durations must be distinct")
        object.__setattr__(self, "windows", MappingProxyType(dict(self.windows)))


CODEX_MAPPING = QuotaMapping("codex-0.163.0-r1", "codex", {"short": 300, "weekly": 10080})  # verified mapping


# ------------------------------------------------------------------ helpers


def _failure(kind: QuotaFailureKind, scope_id: str, requested_at: datetime, received_at: datetime, detail: str,
             retry_at: datetime | None = None) -> QuotaReadFailure:
    return QuotaReadFailure(kind, scope_id, requested_at, received_at, redact_text(detail), retry_at)


def _credits_dict(credits: Credits | None) -> dict[str, bool] | None:
    if credits is None:
        return None
    return {"has_credits": credits.has_credits, "unlimited": credits.unlimited,
            "balance_present": credits.balance_present}


def sanitize_credits(credits: Any) -> dict[str, bool] | None:
    return _credits_dict(parse_credits(credits))


def _epoch_to_utc(value: int) -> datetime:
    return datetime.fromtimestamp(value, tz=timezone.utc)


# ------------------------------------------------------------ normalization


def normalize_rate_limits(
    response: Any,
    mapping: QuotaMapping,
    *,
    scope_id: str,
    requested_at: datetime,
    received_at: datetime,
    requested_mono: float,
    received_mono: float,
    observation_id: str | None = None,
) -> QuotaReadResult:
    def fail(kind: QuotaFailureKind, detail: str) -> QuotaReadFailure:
        return _failure(kind, scope_id, requested_at, received_at, detail)

    parsed = parse_rate_limits_read(response)
    if isinstance(parsed, ProtocolFailure):
        return fail(QuotaFailureKind.UNSUPPORTED, parsed.detail)

    expected = mapping.limit_id
    if parsed.by_limit_id is not None:
        found = parsed.by_limit_id.get(expected)
        if found is None:
            return fail(QuotaFailureKind.MAPPING_MISMATCH, f"limit id {expected!r} absent from rateLimitsByLimitId")
        snapshot = found
        source = "multi"
    else:
        snapshot = parsed.snapshot
        if not mapping.compat_view_allowed_for_id:
            return fail(QuotaFailureKind.MAPPING_MISMATCH, "multi-bucket view absent and compat view not verified")
        if snapshot.limit_id != expected:
            return fail(QuotaFailureKind.MAPPING_MISMATCH, "compat bucket id does not equal the expected id")
        source = "compat"

    if parsed.ordinary_usage_malformed:
        return fail(QuotaFailureKind.INVALID_VALUE, "ordinaryUsageAllowed is not a boolean or null")
    ordinary = parsed.ordinary_usage_allowed
    if snapshot.reached_type is not None:
        return fail(QuotaFailureKind.INSUFFICIENT_ALLOWANCE, f"rateLimitReachedType={snapshot.reached_type}")
    if ordinary is False:
        return fail(QuotaFailureKind.INSUFFICIENT_ALLOWANCE, "ordinaryUsageAllowed is false")

    # Present windows regardless of slot name; the first malformed one fails the read.
    present: list[RateLimitWindow] = []
    for window in snapshot.windows:
        if isinstance(window, ProtocolFailure):
            return fail(QuotaFailureKind.INVALID_VALUE, window.detail)
        present.append(window)

    readings: dict[str, WindowReading] = {}
    for key, duration in mapping.windows.items():
        matches = [w for w in present if w.duration_mins == duration]
        if not matches:
            return fail(QuotaFailureKind.MISSING_WINDOW, f"no window with duration {duration} for {key!r}")
        if len(matches) > 1:
            return fail(QuotaFailureKind.MAPPING_MISMATCH, f"duplicate windows with duration {duration} for {key!r}")
        window = matches[0]
        used, resets = window.used_percent, window.resets_at
        if used is None:
            return fail(QuotaFailureKind.INVALID_VALUE, f"usedPercent invalid for {key!r}")
        if resets is None:
            return fail(QuotaFailureKind.INVALID_VALUE, f"resetsAt missing or invalid for {key!r}")
        try:
            resets_at = _epoch_to_utc(resets)
        except (OverflowError, OSError, ValueError):
            return fail(QuotaFailureKind.INVALID_VALUE, f"resetsAt out of range for {key!r}")
        percent = Decimal(used)
        epoch_id = EpochId(expected, duration, resets)
        if resets_at <= received_at and mapping.idle_rule_verified:
            readings[key] = WindowReading(key, Decimal(0), 0, None, duration, None, WindowState.IDLE)
        else:
            readings[key] = WindowReading(
                key, percent, percent_to_bp_ceil(percent), resets_at, duration, epoch_id, WindowState.ACTIVE
            )

    unmapped = sorted(
        w.duration_mins for w in present if w.duration_mins not in mapping.windows.values()
    )
    evidence: dict[str, Any] = {
        "ordinary_usage_allowed": ordinary,
        "rate_limit_reached_type": None,
        "bucket_source": source,
        "limit_id": expected,
        "plan_type": snapshot.plan_type,
        "spend_control_reached": snapshot.spend_control_reached,
        "usage_precision_bp": USAGE_PRECISION_BP,
        "unmapped_window_durations": unmapped,
    }
    return QuotaObservation(
        observation_id=observation_id or uuid.uuid4().hex,
        scope_id=scope_id,
        mapping_revision=mapping.revision,
        requested_at=requested_at,
        received_at=received_at,
        requested_mono=requested_mono,
        received_mono=received_mono,
        windows=readings,
        credits=_credits_dict(snapshot.credits),
        evidence=evidence,
    )


# ----------------------------------------------------------------- identity


@dataclass(frozen=True)
class AccountIdentity:
    account_type: str
    plan_type: str
    fingerprint: str  # sha256(normalized email + "\n" + plan type); the email is never stored


def compute_fingerprint(email: str, plan_type: str) -> str:
    return hashlib.sha256(f"{email.strip().casefold()}\n{plan_type}".encode("utf-8")).hexdigest()


def check_identity(
    response: Any,
    pinned_fingerprint: str | None,
    *,
    scope_id: str,
    requested_at: datetime,
    received_at: datetime,
) -> AccountIdentity | QuotaReadFailure:
    """Validate an `account/read` response against the pinned fingerprint."""

    def fail(kind: QuotaFailureKind, detail: str) -> QuotaReadFailure:
        return _failure(kind, scope_id, requested_at, received_at, detail)

    parsed = parse_account_read(response)
    if isinstance(parsed, ProtocolFailure):
        return fail(QuotaFailureKind.UNSUPPORTED, parsed.detail)
    account = parsed.account
    if account is None:
        return fail(QuotaFailureKind.AUTH, "no authenticated account")
    if account.account_type != "chatgpt":
        return fail(QuotaFailureKind.AUTH, f"account type {account.account_type!r} is not chatgpt")
    email, plan = account.email, account.plan_type
    if email is None or not email.strip() or plan is None:
        return fail(QuotaFailureKind.UNSUPPORTED, "account lacks email or plan type for a stable identity")
    identity = AccountIdentity("chatgpt", plan, compute_fingerprint(email, plan))
    if pinned_fingerprint is not None and identity.fingerprint != pinned_fingerprint:
        return fail(QuotaFailureKind.IDENTITY_CHANGED, "account fingerprint differs from the pinned identity")
    return identity


# ------------------------------------------------------------------- reader


def retry_deadline(data: ErrorData, now: datetime) -> datetime | None:
    """Trusted retry deadline from structured error data only (never from message text)."""
    if data.retry_after_seconds is not None:
        return now + timedelta(seconds=data.retry_after_seconds)
    for value in data.retry_at_epochs:
        try:
            instant = _epoch_to_utc(value)
        except (OverflowError, OSError, ValueError):
            continue
        if instant > now:
            return instant
    return None


def classify_rpc_error(err: RpcError, now: datetime) -> tuple[QuotaFailureKind, datetime | None]:
    text = err.message.lower()
    data = parse_error_data(err.data)
    status = data.http_status
    if err.code == -32601:
        return QuotaFailureKind.UNSUPPORTED, None
    if status == 429 or "rate limit" in text or "too many requests" in text:
        return QuotaFailureKind.RATE_LIMITED, retry_deadline(data, now)
    if status in (401, 403) or "unauthorized" in text or "not logged in" in text or "authentication" in text \
            or "login" in text:
        return QuotaFailureKind.AUTH, None
    if "usage limit" in text or "insufficient" in text or "quota" in text:
        return QuotaFailureKind.INSUFFICIENT_ALLOWANCE, retry_deadline(data, now)
    return QuotaFailureKind.BLOCKING_ERROR, None


class CodexQuotaReader:
    """`QuotaReader` over a handshaken `AppServerClient`."""

    def __init__(
        self,
        client: AppServerClient,
        mapping: QuotaMapping,
        clock: Clock,
        *,
        pinned_fingerprint: str | None = None,
        timeout: float = 15.0,
        observation_id_factory: Callable[[], str] | None = None,
    ) -> None:
        self._client = client
        self._mapping = mapping
        self._clock = clock
        self._pinned = pinned_fingerprint
        self._timeout = timeout
        self._new_id = observation_id_factory or (lambda: uuid.uuid4().hex)

    def read(self, scope_id: str, mapping_revision: str) -> QuotaReadResult:
        now = self._clock.now()
        if mapping_revision != self._mapping.revision:
            return _failure(QuotaFailureKind.UNSUPPORTED, scope_id, now, now,
                            "requested mapping revision does not match the configured mapping")
        if self._pinned is not None:
            started = self._clock.now()
            try:
                account = self._client.request("account/read", {"refreshToken": False}, self._timeout)
            except AppServerError as exc:
                return self._transport_failure(exc, scope_id, started)
            identity = check_identity(account, self._pinned, scope_id=scope_id, requested_at=started,
                                      received_at=self._clock.now())
            if isinstance(identity, QuotaReadFailure):
                return identity
        requested_at, requested_mono = self._clock.now(), self._clock.monotonic()
        try:
            response = self._client.request("account/rateLimits/read", None, self._timeout)
        except AppServerError as exc:
            return self._transport_failure(exc, scope_id, requested_at)
        received_at, received_mono = self._clock.now(), self._clock.monotonic()
        return normalize_rate_limits(
            response,
            self._mapping,
            scope_id=scope_id,
            requested_at=requested_at,
            received_at=received_at,
            requested_mono=requested_mono,
            received_mono=received_mono,
            observation_id=self._new_id(),
        )

    def _transport_failure(self, exc: AppServerError, scope_id: str, requested_at: datetime) -> QuotaReadFailure:
        received_at = self._clock.now()
        if isinstance(exc, RpcError):
            kind, retry_at = classify_rpc_error(exc, received_at)
            return _failure(kind, scope_id, requested_at, received_at, f"rpc error {exc.code}: {exc.message}",
                            retry_at)
        if isinstance(exc, RpcTimeout):
            return _failure(QuotaFailureKind.TRANSPORT, scope_id, requested_at, received_at, "request timed out")
        if isinstance(exc, TransportClosed):
            return _failure(QuotaFailureKind.TRANSPORT, scope_id, requested_at, received_at, "connection closed")
        return _failure(QuotaFailureKind.TRANSPORT, scope_id, requested_at, received_at, type(exc).__name__)

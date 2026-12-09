"""Policy inputs and outputs: slices, task candidates, durable state, actions, reasons and decisions.
Public: Decision, Action, Reason, SliceSpec, TaskCandidate, DurableState. Imports only core, interfaces and epoch.
"""

from __future__ import annotations

import enum
import math
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Mapping, Sequence

from ...epoch import EpochId
from ...interfaces import require_utc


@dataclass(frozen=True)
class SliceSpec:
    name: str
    estimates_bp: Mapping[str, int]  # positive int per governing window key

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("slice name must be non-empty")
        if not self.estimates_bp:
            raise ValueError("slice needs estimates")
        for key, est in self.estimates_bp.items():
            if isinstance(est, bool) or not isinstance(est, int) or est <= 0:
                raise ValueError(f"estimate for {key!r} must be a positive integer")
        object.__setattr__(self, "estimates_bp", dict(self.estimates_bp))


@dataclass(frozen=True)
class TaskCandidate:
    task_id: str
    base_priority: int  # 0..99
    waiting_since: datetime  # when the task last became runnable (ranking tie-break)
    slices: Sequence[SliceSpec]  # preferred order, non-empty
    eligible_wait_s: float = 0.0  # accumulated eligible wait, frozen as of `eligible_since` (or now)
    eligible_since: datetime | None = None  # start of the currently running eligible stretch
    dependencies_satisfied: bool = True
    retry_at: datetime | None = None
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        if isinstance(self.base_priority, bool) or not isinstance(self.base_priority, int) or not 0 <= self.base_priority <= 99:
            raise ValueError("base_priority must be an int in [0, 99]")
        if not self.slices:
            raise ValueError("a task needs at least one slice")
        names = [s.name for s in self.slices]
        if len(set(names)) != len(names):
            raise ValueError("slice names must be distinct")
        if not math.isfinite(self.eligible_wait_s) or self.eligible_wait_s < 0:
            raise ValueError("eligible_wait_s must be finite and non-negative")
        object.__setattr__(self, "slices", tuple(self.slices))
        for v in (self.waiting_since, self.eligible_since, self.retry_at, self.expires_at):
            if v is not None:
                require_utc(v)


@dataclass(frozen=True)
class DurableState:
    stopped: bool = False
    paused: bool = False
    outstanding_attempt_id: str | None = None
    scope_verified: bool = True
    provider_retry_until: datetime | None = None
    charged_bp: int = 0  # settled weekly charge for the claim day
    reserved_bp: int = 0  # unsettled reservations for the claim day (includes an attempt's own)
    ledger_day: date | None = None  # local day the ledger totals belong to, when known
    consecutive_read_failures: int = 0  # drives backoff for failures / unchanged due resets
    kickstart_fired: bool = False  # a kickstart was sent and no ACTIVE short window has been observed since
    kickstart_attempts: int = 0  # consecutive kickstarts without an observed ACTIVE short window
    kickstart_finished_at: datetime | None = None  # when the last kickstart attempt resolved (None: not yet)
    kickstart_period: EpochId | None = None  # weekly epoch the attempt count belongs to (a new epoch resets it)

    def __post_init__(self) -> None:
        if self.provider_retry_until is not None:
            require_utc(self.provider_retry_until)
        if self.charged_bp < 0 or self.reserved_bp < 0 or self.consecutive_read_failures < 0:
            raise ValueError("ledger values and failure counts must be non-negative")


# ------------------------------------------------------------------ outputs


class Action(str, enum.Enum):
    DISPATCH = "dispatch"
    WAIT = "wait"
    READ_QUOTA = "read_quota"
    REFRESH_QUOTA = "refresh_quota"
    REFUSE = "refuse"


class Reason(str, enum.Enum):
    EMPTY_QUEUE = "empty_queue"
    DEPENDENCIES_OR_RETRY = "dependencies_or_retry"
    TASK_EXPIRED = "task_expired"
    PAUSED = "paused"
    STOPPED = "stopped"
    DISALLOWED_DAY = "disallowed_day"
    ATTEMPT_OUTSTANDING = "attempt_outstanding"
    SCOPE_UNVERIFIED = "scope_unverified"
    PROVIDER_RETRY_DEADLINE = "provider_retry_deadline"
    LEDGER_DAY_MISMATCH = "ledger_day_mismatch"
    NO_OBSERVATION = "no_observation"
    QUOTA_READ_FAILED = "quota_read_failed"
    STALE_OBSERVATION = "stale_observation"
    MISSING_WINDOW = "missing_window"
    MAPPING_MISMATCH = "mapping_mismatch"
    INVALID_OBSERVATION = "invalid_observation"
    RESET_DUE = "reset_due"
    IDLE_UNVERIFIED = "idle_unverified"
    INSUFFICIENT_WINDOW = "insufficient_window"  # per-window detail in blocking_windows
    DAILY_CAP = "daily_cap"
    NEVER_FITS = "never_fits"
    DISPATCHABLE = "dispatchable"
    POLICY_REVISION_CHANGED = "policy_revision_changed"
    DAY_CHANGED = "day_changed"
    OUTSIDE_RUN_PERIOD = "outside_run_period"
    BEFORE_SHORT_TAIL = "before_short_tail"
    KICKSTART = "kickstart"  # decision reason when the dispatch is a window kickstart
    KICKSTART_PENDING = "kickstart_pending"  # a kickstart was sent; waiting for the short window to turn ACTIVE
    KICKSTART_EXHAUSTED = "kickstart_exhausted"  # kickstart_max_attempts reached without an ACTIVE short window


@dataclass(frozen=True)
class Decision:
    action: Action
    policy_revision: str
    reasons: tuple[Reason, ...]
    next_check_at: datetime
    observation_id: str | None = None
    task_id: str | None = None
    slice_name: str | None = None
    estimates_bp: Mapping[str, int] | None = None
    blocking_windows: tuple[str, ...] = ()
    task_blocks: Mapping[str, tuple[Reason, ...]] = field(default_factory=dict)
    never_fit_task_ids: tuple[str, ...] = ()
    local_day: date | None = None
    kickstart: bool = False  # the dispatch starts an idle short window; task_id None = the built-in turn

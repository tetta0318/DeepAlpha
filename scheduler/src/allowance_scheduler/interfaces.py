"""Cross-component interfaces (see scheduler/README.md, "Cross-component interfaces").

Every component depends on these types instead of on each other. All of them
can be satisfied by fixtures that need neither network access nor an account.

Units: 1 bp = 0.01 percentage point; 10000 bp = 100 %. Stored instants are
timezone-aware UTC datetimes. Relative in-process deadlines use monotonic time.
"""

from __future__ import annotations

import enum
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, Decimal
from typing import Any, Mapping, Protocol, Union, runtime_checkable

BP_PER_PERCENT = 100
FULL_BP = 10_000


def percent_to_bp_ceil(used_percent: Decimal) -> int:
    """Convert an exact reported percentage to basis points, rounding up."""
    if not isinstance(used_percent, Decimal):
        raise TypeError("used_percent must be a Decimal")
    if not used_percent.is_finite():
        raise ValueError("used_percent must be finite")
    return int((used_percent * BP_PER_PERCENT).to_integral_value(rounding=ROUND_CEILING))


def delta_bp_ceil(before_percent: Decimal, after_percent: Decimal) -> int:
    """Subtract exact decimals first, then round a positive delta up to bp.

    A zero or negative delta is returned as-is (0 or negative bp, rounded
    toward +inf); callers decide whether that is ambiguous.
    """
    return percent_to_bp_ceil(after_percent - before_percent)


def require_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValueError("instants must be timezone-aware UTC")
    return value


# The provider's reported reset instant for one window can drift by about a
# second between reads (observed live on codex-cli 0.163.0: 1797092109 then
# 1797092110). Epoch identity therefore tolerates small reset differences.
EPOCH_RESET_TOLERANCE_S = 120


def same_epoch(a: str | None, b: str | None, tolerance_s: int = EPOCH_RESET_TOLERANCE_S) -> bool:
    """Compare two window epoch ids.

    Ids of the form ``"<limit>|<duration>|<resets_epoch_seconds>"`` match when the
    limit and duration are equal and the reset instants differ by at most
    ``tolerance_s``. Any other form must match exactly. Unknown (None) never matches.
    """
    if a is None or b is None:
        return False
    if a == b:
        return True
    pa, pb = a.split("|"), b.split("|")
    if len(pa) != 3 or len(pb) != 3 or pa[:2] != pb[:2]:
        return False
    try:
        ra, rb = int(pa[2]), int(pb[2])
    except ValueError:
        return False
    return abs(ra - rb) <= tolerance_s


# --------------------------------------------------------------------- clock


@runtime_checkable
class Clock(Protocol):
    def now(self) -> datetime:
        """Current instant, timezone-aware UTC."""

    def monotonic(self) -> float:
        """Monotonic seconds for relative deadlines inside one process."""


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def monotonic(self) -> float:
        return time.monotonic()


class FakeClock:
    """Deterministic clock for tests. `advance` moves both time bases."""

    def __init__(self, start: datetime, monotonic_start: float = 1000.0) -> None:
        self._now = require_utc(start)
        self._mono = monotonic_start

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._mono

    def advance(self, seconds: float) -> None:
        if seconds < 0 or not math.isfinite(seconds):
            raise ValueError("advance requires a finite non-negative duration")
        self._now += timedelta(seconds=seconds)
        self._mono += seconds

    def set(self, instant: datetime) -> None:
        """Jump wall time (monotonic follows forward jumps only)."""
        instant = require_utc(instant)
        delta = (instant - self._now).total_seconds()
        self._now = instant
        if delta > 0:
            self._mono += delta


# --------------------------------------------------------------- quota reads


class WindowState(str, enum.Enum):
    ACTIVE = "active"  # a current epoch with usage and a reset instant
    IDLE = "idle"  # previous window ended, next one opens on first use (probe-verified rule only)


@dataclass(frozen=True)
class WindowReading:
    """One governing quota window, already mapped to a named scheduler key."""

    key: str  # e.g. "short", "weekly"
    used_percent: Decimal  # exact reported value, used for settlement arithmetic
    used_bp: int  # percent_to_bp_ceil(used_percent), used for admission
    resets_at: datetime | None  # UTC; None only when state is IDLE
    duration_mins: int | None
    epoch_id: str | None  # live-verified identity (e.g. bucket|duration|resets_at); None if unknown
    state: WindowState = WindowState.ACTIVE

    def __post_init__(self) -> None:
        if self.used_bp != percent_to_bp_ceil(self.used_percent):
            raise ValueError("used_bp must equal the ceiling of used_percent in bp")
        if self.resets_at is not None:
            require_utc(self.resets_at)


@dataclass(frozen=True)
class QuotaObservation:
    """A fresh, complete read for a pinned scope and mapping revision."""

    observation_id: str
    scope_id: str
    mapping_revision: str
    requested_at: datetime
    received_at: datetime
    requested_mono: float
    received_mono: float
    windows: Mapping[str, WindowReading]
    credits: Mapping[str, Any] | None = None  # sanitized provider credit info, evidence only
    evidence: Mapping[str, Any] = field(default_factory=dict)  # sanitized extras, e.g. ordinary_usage_allowed

    def __post_init__(self) -> None:
        require_utc(self.requested_at)
        require_utc(self.received_at)
        if self.received_mono < self.requested_mono:
            raise ValueError("received_mono precedes requested_mono")
        for key, reading in self.windows.items():
            if reading.key != key:
                raise ValueError("window mapping key mismatch")


class QuotaFailureKind(str, enum.Enum):
    TRANSPORT = "transport"
    AUTH = "auth"
    IDENTITY_CHANGED = "identity_changed"
    RATE_LIMITED = "rate_limited"  # provider-classified limit error, may carry retry_at
    INSUFFICIENT_ALLOWANCE = "insufficient_allowance"
    MAPPING_MISMATCH = "mapping_mismatch"  # bucket absent, ambiguous, or wrong scope/revision
    MISSING_WINDOW = "missing_window"
    INVALID_VALUE = "invalid_value"
    UNSUPPORTED = "unsupported"  # unverified binary/profile or unknown response shape
    BLOCKING_ERROR = "blocking_error"  # generic blocking quota error


@dataclass(frozen=True)
class QuotaReadFailure:
    kind: QuotaFailureKind
    scope_id: str
    requested_at: datetime
    received_at: datetime
    detail: str = ""  # sanitized, no secrets or account identifiers
    retry_at: datetime | None = None  # trusted provider retry deadline (lower bound)


QuotaReadResult = Union[QuotaObservation, QuotaReadFailure]


@runtime_checkable
class QuotaReader(Protocol):
    def read(self, scope_id: str, mapping_revision: str) -> QuotaReadResult: ...


# ------------------------------------------------------------------ executor


class DispatchOutcome(str, enum.Enum):
    ACCEPTED = "accepted"  # correlated start evidence, turn_id known
    REJECTED = "rejected"  # definitely rejected, no model work started
    UNSENT = "unsent"  # definitely not written to the provider
    UNKNOWN = "unknown"  # may have started: never replay automatically


class TurnStatus(str, enum.Enum):
    NOT_FOUND = "not_found"
    RUNNING = "running"
    COMPLETED = "completed"
    INTERRUPTED = "interrupted"
    FAILED = "failed"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ExecutorHandle:
    """Durable handle produced by prepare; persisted before dispatch."""

    attempt_id: str
    thread_id: str | None
    workspace: str
    data: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TurnRequest:
    attempt_id: str
    correlation_id: str
    prompt: str
    settings: Mapping[str, Any]  # model, effort, speed, sandbox, output schema...
    deadline_mono: float


@dataclass(frozen=True)
class DispatchResult:
    outcome: DispatchOutcome
    turn_id: str | None = None
    detail: str = ""
    retry_at: datetime | None = None


@dataclass(frozen=True)
class TurnState:
    status: TurnStatus
    turn_id: str | None = None
    output: Any = None  # raw final output, evidence for the workload validator
    detail: str = ""


@runtime_checkable
class Executor(Protocol):
    def prepare(self, attempt_id: str, workspace: str, thread_id: str | None) -> ExecutorHandle:
        """Create/resume the thread and workspace. Must not consume model allowance."""

    def dispatch(self, handle: ExecutorHandle, request: TurnRequest) -> DispatchResult: ...

    def inspect(self, handle: ExecutorHandle, turn_id: str | None) -> TurnState: ...

    def interrupt(self, handle: ExecutorHandle, turn_id: str) -> None:
        """Request interruption. Acknowledgement alone is not terminal evidence."""


# ------------------------------------------------------------------ workload


class ResultStatus(str, enum.Enum):
    COMPLETED = "completed"
    CHECKPOINTED = "checkpointed"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class WorkloadResult:
    status: ResultStatus
    summary: str
    progress_marker: str | None = None  # required for CHECKPOINTED, must advance
    remaining_work: str | None = None
    artifacts: tuple[Mapping[str, str], ...] = ()  # {"path": relative, "sha256": digest}
    evidence: Mapping[str, Any] = field(default_factory=dict)


class WorkloadFailureKind(str, enum.Enum):
    INVALID_INPUT = "invalid_input"
    INVALID_OUTPUT = "invalid_output"
    NO_PROGRESS = "no_progress"
    UNAUTHORIZED = "unauthorized"
    TRANSIENT = "transient"


@dataclass(frozen=True)
class WorkloadFailure:
    kind: WorkloadFailureKind
    detail: str
    retryable: bool = False


@dataclass(frozen=True)
class TurnContext:
    workspace: str
    prompt: str
    settings: Mapping[str, Any]


@runtime_checkable
class Workload(Protocol):
    kind: str
    version: int

    def validate_input(self, payload: Mapping[str, Any]) -> WorkloadFailure | None: ...

    def prepare_context(
        self,
        task_id: str,
        attempt_id: str,
        payload: Mapping[str, Any],
        slice_name: str,
        checkpoint: WorkloadResult | None,
    ) -> TurnContext | WorkloadFailure: ...

    def validate_result(
        self,
        task_id: str,
        attempt_id: str,
        payload: Mapping[str, Any],
        checkpoint: WorkloadResult | None,
        output: Any,
    ) -> WorkloadResult | WorkloadFailure: ...

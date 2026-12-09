"""Phase 1: pure quota admission, wake-up and active-turn monitoring policy.

Nothing here performs I/O, reads a clock, or draws randomness. The host passes `now_utc` (persisted/calendar
time) and `now_mono` (relative deadlines and freshness) and, where jitter is needed, an `rng_value` in [0, 1).

Conventions
- Reason codes are machine-stable string enums; `blocking_windows` names the governing window keys that caused
  a capacity block.
- `Decision.next_check_at` is always set and strictly after `now_utc`. It is the earliest instant at which
  re-evaluation can change the outcome (or the retry point if a requested read does not happen). Queue/control
  changes are additional host-driven wake-ups.

Modules: `config` (PolicyConfig, profiles), `types` (inputs and outputs), `calendar` (local days, backoff),
`observation` (the shared observation check), `admission` (`decide`, `revalidate_claim`), `monitor`.
"""

from .admission import (
    RevalidationResult,
    check_observation,
    decide,
    effective_priority,
    kickstart_slice,
    revalidate_claim,
    run_period_start,
    turn_deadline_cap,
)
from .calendar import backoff_delay, day_allowed, local_day, next_local_day_start
from .config import (
    KICKSTART_KIND,
    KICKSTART_PROJECT,
    KICKSTART_SLICE_NAME,
    SHORT_KEY,
    PolicyConfig,
    all_days_profile,
    deepalpha_profile,
)
from .monitor import (
    MonitorAction,
    MonitorDecision,
    MonitorReason,
    monitor,
    monitor_observation_valid,
)
from .observation import ObservationFindings, inspect_observation, short_idle
from .types import Action, Decision, DurableState, Reason, SliceSpec, TaskCandidate

__all__ = [
    "Action", "Decision", "DurableState", "KICKSTART_KIND", "KICKSTART_PROJECT", "KICKSTART_SLICE_NAME",
    "MonitorAction", "MonitorDecision", "MonitorReason", "ObservationFindings", "PolicyConfig", "Reason",
    "RevalidationResult", "SHORT_KEY", "SliceSpec", "TaskCandidate", "all_days_profile", "backoff_delay",
    "check_observation", "day_allowed", "decide", "deepalpha_profile", "effective_priority",
    "inspect_observation", "kickstart_slice", "local_day", "monitor", "monitor_observation_valid",
    "next_local_day_start", "revalidate_claim", "run_period_start", "short_idle", "turn_deadline_cap",
]

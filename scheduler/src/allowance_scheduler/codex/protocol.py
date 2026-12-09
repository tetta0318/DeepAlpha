"""Typed views of the App Server messages the scheduler uses, and the only code that walks their raw dicts.

Entry points: `parse_account_read`, `parse_rate_limits_read`, `parse_thread_response` (thread/start, thread/resume),
`parse_thread_read`, `parse_turns_list`, `parse_turn_start_response`, `parse_notification` (turn/started,
turn/completed, item/completed), `parse_error_data`, `parse_command_approval`. Parsers ignore unknown keys and
return `ProtocolFailure` (or a `None` field) for a missing or mistyped required key. Depends on nothing in the package.
Public: parse_account_read, parse_rate_limits_read, parse_turn, ProtocolFailure. Imports only the stdlib.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, TypeGuard

TERMINAL_STATUSES = ("completed", "interrupted", "failed")


@dataclass(frozen=True)
class ProtocolFailure:
    kind: str  # "shape" (the message is not the expected object) or "invalid_value" (a field has a bad type/range)
    detail: str


def is_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def error_info_name(info: Any) -> str | None:
    """`CodexErrorInfo` is a bare string or a one-key object whose key is the variant name."""
    if isinstance(info, str):
        return info
    if isinstance(info, dict) and len(info) == 1:
        return next(iter(info))
    return None


# ------------------------------------------------------------------ account/read


@dataclass(frozen=True)
class Account:
    account_type: str | None
    email: str | None
    plan_type: str | None


@dataclass(frozen=True)
class AccountResponse:
    account: Account | None  # None: no authenticated account


def parse_account_read(raw: Any) -> AccountResponse | ProtocolFailure:
    if not isinstance(raw, dict):
        return ProtocolFailure("shape", "account response has an unexpected shape")
    account = raw.get("account")
    if account is None:
        return AccountResponse(None)
    if not isinstance(account, dict):
        return ProtocolFailure("shape", "account has an unexpected shape")
    return AccountResponse(Account(_str_or_none(account.get("type")), _str_or_none(account.get("email")),
                                   _str_or_none(account.get("planType"))))


# ----------------------------------------------------------- account/rateLimits/read


@dataclass(frozen=True)
class Credits:
    has_credits: bool
    unlimited: bool
    balance_present: bool


def parse_credits(raw: Any) -> Credits | None:
    if not isinstance(raw, dict):
        return None
    return Credits(raw.get("hasCredits") is True, raw.get("unlimited") is True, raw.get("balance") is not None)


@dataclass(frozen=True)
class RateLimitWindow:
    duration_mins: int  # always a positive int here
    used_percent: int | None  # None: missing or not an int in [0, 100]
    resets_at: int | None  # epoch seconds; None: missing or not a positive int


@dataclass(frozen=True)
class RateLimitSnapshot:
    limit_id: str | None
    plan_type: str | None
    reached_type: str | None  # rateLimitReachedType, as text; None when absent
    spend_control_reached: Any  # passed through to observation evidence as reported
    credits: Credits | None
    windows: tuple[RateLimitWindow | ProtocolFailure, ...]  # present primary/secondary slots, in that order


@dataclass(frozen=True)
class RateLimitsResponse:
    snapshot: RateLimitSnapshot  # the compat `rateLimits` view
    by_limit_id: Mapping[str, RateLimitSnapshot | None] | None  # None: map absent; a None entry: not an object
    ordinary_usage_allowed: bool | None
    ordinary_usage_malformed: bool  # ordinaryUsageAllowed was present but neither a boolean nor null


def _parse_window(slot: str, raw: Any) -> RateLimitWindow | ProtocolFailure:
    if not isinstance(raw, dict):
        return ProtocolFailure("invalid_value", f"{slot} window is not an object")
    duration = raw.get("windowDurationMins")
    if not is_int(duration) or duration <= 0:
        return ProtocolFailure("invalid_value", f"{slot} window has a missing or invalid duration")
    used, resets = raw.get("usedPercent"), raw.get("resetsAt")
    return RateLimitWindow(duration, used if is_int(used) and 0 <= used <= 100 else None,
                           resets if is_int(resets) and resets > 0 else None)


def _parse_snapshot(raw: Mapping[str, Any]) -> RateLimitSnapshot:
    reached = raw.get("rateLimitReachedType")
    windows = tuple(_parse_window(slot, raw[slot]) for slot in ("primary", "secondary") if raw.get(slot) is not None)
    return RateLimitSnapshot(_str_or_none(raw.get("limitId")), _str_or_none(raw.get("planType")),
                             None if reached is None else str(reached), raw.get("spendControlReached"),
                             parse_credits(raw.get("credits")), windows)


def parse_rate_limits_read(raw: Any) -> RateLimitsResponse | ProtocolFailure:
    if not isinstance(raw, dict) or not isinstance(raw.get("rateLimits"), dict):
        return ProtocolFailure("shape", "response lacks a rateLimits object")
    by_id = raw.get("rateLimitsByLimitId")
    if by_id is not None and not isinstance(by_id, dict):
        return ProtocolFailure("shape", "rateLimitsByLimitId has an unexpected type")
    ordinary = raw.get("ordinaryUsageAllowed")
    malformed = ordinary is not None and not isinstance(ordinary, bool)
    return RateLimitsResponse(
        snapshot=_parse_snapshot(raw["rateLimits"]),
        by_limit_id=None if by_id is None else {
            str(k): _parse_snapshot(v) if isinstance(v, dict) else None for k, v in by_id.items()},
        ordinary_usage_allowed=None if malformed else ordinary, ordinary_usage_malformed=malformed)


# ----------------------------------------------------------------- turns and items


@dataclass(frozen=True)
class TurnItem:
    type: str | None
    id: str | None
    text: str | None
    phase: str | None
    client_id: str | None  # userMessage.clientId (the correlation id we sent)

    @property
    def agent_message(self) -> tuple[str | None, str] | None:
        """(phase, text) when this is an agent message with text."""
        return (self.phase, self.text) if self.type == "agentMessage" and self.text is not None else None


@dataclass(frozen=True)
class TurnError:
    message: str
    info: str | None  # the codexErrorInfo variant name


@dataclass(frozen=True)
class Turn:
    id: str
    status: str | None  # inProgress | completed | interrupted | failed
    error: TurnError | None
    items: tuple[TurnItem, ...]


def parse_item(raw: Any) -> TurnItem | None:
    if not isinstance(raw, dict):
        return None
    return TurnItem(_str_or_none(raw.get("type")), _str_or_none(raw.get("id")), _str_or_none(raw.get("text")),
                    _str_or_none(raw.get("phase")), _str_or_none(raw.get("clientId")))


def parse_turn(raw: Any) -> Turn | None:
    """A `Turn`; None unless it is an object with a non-empty string id."""
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not raw["id"]:
        return None
    err = raw.get("error")
    error = TurnError(str(err.get("message", "")), error_info_name(err.get("codexErrorInfo"))) \
        if isinstance(err, dict) else None
    raw_items = raw.get("items")
    items = tuple(i for i in (parse_item(x) for x in raw_items) if i is not None) if isinstance(raw_items, list) else ()
    return Turn(raw["id"], _str_or_none(raw.get("status")), error, items)


def parse_turn_start_response(raw: Any) -> Turn | None:
    """`turn/start` result: the started turn, or None when it lacks a turn id."""
    return parse_turn(raw.get("turn")) if isinstance(raw, dict) else None


@dataclass(frozen=True)
class ThreadResponse:
    thread_id: str | None  # thread/start and thread/resume: the thread id (None when absent or empty)
    cwd: str | None


def parse_thread_response(raw: Any) -> ThreadResponse:
    thread = raw.get("thread") if isinstance(raw, dict) else None
    new_id = thread.get("id") if isinstance(thread, dict) else None
    cwd = raw.get("cwd") if isinstance(raw, dict) else None
    return ThreadResponse(new_id if isinstance(new_id, str) and new_id else None, _str_or_none(cwd))


def parse_thread_read(raw: Any) -> bool:
    """`thread/read`: whether the thread reports an `active` status."""
    thread = raw.get("thread") if isinstance(raw, dict) else None
    status = thread.get("status") if isinstance(thread, dict) else None
    return isinstance(status, dict) and status.get("type") == "active"


@dataclass(frozen=True)
class TurnsPage:
    turns: tuple[Turn, ...]
    next_cursor: str | None


def parse_turns_list(raw: Any) -> TurnsPage | ProtocolFailure:
    """`thread/turns/list`: every entry must be an object with a string id, else the page is unusable."""
    data = raw.get("data") if isinstance(raw, dict) else None
    if not isinstance(data, list):
        return ProtocolFailure("shape", "turns page lacks a data list")
    turns: list[Turn] = []
    for entry in data:
        turn = parse_turn(entry)
        if turn is None:
            if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                turn = Turn(entry["id"], _str_or_none(entry.get("status")), None, ())  # empty id string
            else:
                return ProtocolFailure("shape", "turns page entry lacks a string id")
        turns.append(turn)
    cursor = raw.get("nextCursor")
    return TurnsPage(tuple(turns), cursor if isinstance(cursor, str) and cursor else None)


# ------------------------------------------------------------------ notifications


@dataclass(frozen=True)
class TurnNotification:
    """turn/started (`started` True) or turn/completed."""

    thread_id: str
    turn: Turn | None
    started: bool


@dataclass(frozen=True)
class ItemCompleted:
    thread_id: str
    turn_id: str
    item: TurnItem


def parse_notification(method: Any, params: Any) -> TurnNotification | ItemCompleted | None:
    if not isinstance(params, dict) or not isinstance(params.get("threadId"), str):
        return None
    thread_id = params["threadId"]
    if method in ("turn/started", "turn/completed"):
        return TurnNotification(thread_id, parse_turn(params.get("turn")), method == "turn/started")
    if method == "item/completed":
        turn_id, item = params.get("turnId"), parse_item(params.get("item"))
        if isinstance(turn_id, str) and item is not None and item.agent_message is not None:
            return ItemCompleted(thread_id, turn_id, item)
    return None


# ----------------------------------------------------------- errors and requests


@dataclass(frozen=True)
class ErrorData:
    """What the scheduler reads from a JSON-RPC error's `data`."""

    info: str | None  # codexErrorInfo variant
    http_status: int | None
    retry_after_seconds: float | None  # first valid of retryAfterSeconds / retry_after_seconds / retryAfter
    retry_at_epochs: tuple[int, ...] = field(default=())  # positive ints under retryAt / resetsAt / resets_at


def parse_error_data(raw: Any) -> ErrorData:
    if isinstance(raw, str):
        return ErrorData(raw, None, None)
    if not isinstance(raw, dict):
        return ErrorData(None, None, None)
    status = raw.get("httpStatus") or raw.get("status")
    after = None
    for key in ("retryAfterSeconds", "retry_after_seconds", "retryAfter"):
        value = raw.get(key)
        if (is_int(value) or isinstance(value, float)) and 0 <= value <= 7 * 24 * 3600:
            after = float(value)
            break
    epochs = tuple(v for v in (raw.get(k) for k in ("retryAt", "resetsAt", "resets_at")) if is_int(v) and v > 0)
    return ErrorData(error_info_name(raw.get("codexErrorInfo")), status if is_int(status) else None, after, epochs)


@dataclass(frozen=True)
class CommandApproval:
    thread_id: str | None
    command: str | None
    cwd: str | None
    network_context: bool


def parse_command_approval(raw: Any) -> CommandApproval | None:
    if not isinstance(raw, dict):
        return None
    return CommandApproval(_str_or_none(raw.get("threadId")), _str_or_none(raw.get("command")),
                           _str_or_none(raw.get("cwd")), bool(raw.get("networkApprovalContext")))

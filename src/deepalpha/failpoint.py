"""Named stop points for crash-recovery tests, selected by DEEPALPHA_STOP_AT.

Public: POINTS, validate(), failpoint(name). A stdlib-only leaf: import no other deepalpha module.
"""

import os

POINTS = frozenset({
    "submit.reserved", "workspace.submission_saved", "submit.prepared", "submit.enqueued",
    "submit.recorded", "thought.next_saved", "thought.record_saved", "thought.rejection_saved",
    "collect.committed", "advance.result_written", "advance.ingested", "advance.digests_planned",
    "advance.files_prepared", "advance.prepared", "advance.enqueued", "advance.id_recorded",
    "advance.submitted", "acquire.prepared", "acquire.body_written", "acquire.fetched",
    "acquire.finalized", "acquire.result_written", "report.written", "report.closed",
    "ops.transition_saved", "ops.cycle_prepared", "ops.cycle_opened", "ops.closed",
    "dispatch.reserved", "dispatch.settled", "stop.recorded", "event.written",
})
STOP_EXIT = 86
_calls: dict[str, int] = {}


def _target() -> tuple[str, int] | None:
    value = os.environ.get("DEEPALPHA_STOP_AT", "")
    if not value:
        return None
    name, separator, count = value.partition("#")
    if separator:
        if not (count.isascii() and count.isdigit() and int(count) >= 1):
            raise ValueError(f"Invalid DEEPALPHA_STOP_AT count: {value!r}")
        number = int(count)
    else:
        number = 1
    if name not in POINTS:
        raise ValueError(f"Unknown DEEPALPHA_STOP_AT stop point: {name!r}")
    return name, number


def validate() -> None:
    """Raise ValueError when DEEPALPHA_STOP_AT is set but malformed or unknown."""
    _target()


def failpoint(name: str) -> None:
    """Exit the process with status 86 at the selected call of a named stop point."""
    if name not in POINTS:
        raise ValueError(f"Unknown stop point: {name!r}")
    target = _target()
    if target is None or target[0] != name:
        return
    _calls[name] = _calls.get(name, 0) + 1
    if _calls[name] == target[1]:
        os._exit(STOP_EXIT)

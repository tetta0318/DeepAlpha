"""Receive review material of a continuous task, judge duplicates and due times, and open the cycle that consumes it.

Public: request_review, periodic_review, open_review_cycle, review_hours, due_time, utc_now, format_utc. Every
change of ops.json runs under .ops.lock as one atomic replacement; reading and hashing the file happen before any change.
"""

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
from uuid import uuid4

from ..failpoint import failpoint
from ..gleaner import SubmissionError
from ..workspace import (
    InitialSubmission, ReviewError, is_stopped, load_ops, load_task, lock_ops, new_ops, read_source, save_ops, store_source,
    task_directory,
)
from .handoff import prepare_cycle_inputs
from .probe import probe_step

DEFAULT_HOURS = 24
MAX_HOURS = 8760
_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_OPEN = ("ready", "active", "next_cycle", "waiting_review")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def format_utc(moment: datetime) -> str:
    """Return ``moment`` as UTC RFC 3339 with whole seconds and a Z."""
    if moment.tzinfo is None:
        raise ValueError("The clock must return an aware datetime.")
    return moment.astimezone(timezone.utc).strftime(_FORMAT)


def due_time(base: str, hours: int) -> str:
    """Return ``base`` (a stored UTC time) plus ``hours`` in the stored format."""
    return format_utc(datetime.strptime(base, _FORMAT).replace(tzinfo=timezone.utc) + timedelta(hours=hours))


def review_hours(task: dict) -> int:
    return task["schedule"].get("review_hours", DEFAULT_HOURS)


def _refuse_stopped(directory):
    if is_stopped(directory):
        raise ReviewError("The task is stopped.", code="task_stopped")


def _continuous(data_dir, task_id):
    task = load_task(data_dir, task_id)
    if task["schedule"]["mode"] != "continuous":
        raise ReviewError("Only a continuous task has reviews.", code="review_not_continuous")
    return task


def _target_cycle(ops):
    return ops["current_cycle"] if ops["status"] == "ready" else ops["current_cycle"] + 1


def _result(name, ops, ref):
    return {"result": name, "cycle": _target_cycle(ops), "sha256": ref["sha256"] if ref else None}


def _intake(directory, task, ops, file, clock):
    """Read, judge and keep one version under the held lock; return (result name, ref or None, ops changed)."""
    watch = task["schedule"].get("watch_file")
    if file is not None and watch and os.path.abspath(file) != watch:
        raise ReviewError("The file is not the watched file of this task.", code="review_source_conflict")
    path = Path(file) if file is not None else (Path(watch) if watch else None)
    pending, consumed = ops["pending_source"], ops["consumed_source"]
    if path is None:  # no watched file and none given: only a received version can be pending
        return ("already_pending", pending, False) if pending else ("unchanged", None, False)
    data = read_source(path)
    digest = hashlib.sha256(data).hexdigest()
    if pending is not None:
        if pending["sha256"] == digest:
            return "already_pending", pending, False
        raise ReviewError("A different version is already pending.", code="review_pending")
    if consumed is not None and consumed["sha256"] == digest:
        return "unchanged", consumed, False
    ref = store_source(directory, data)
    ops["pending_source"] = {**ref, "origin": {"kind": "watch" if watch else "manual", "name": path.name},
                             "received_at": format_utc(clock())}
    return "pending", ops["pending_source"], True


def request_review(data_dir: Path, task_id: str, file: Path | str | None = None, *,
                   clock: Callable[[], datetime] = utc_now, fetcher=None) -> dict:
    """Take the watched file (or ``file``) now; return {result, cycle, sha256} with unchanged, pending or already_pending.

    A refusal raises ReviewError (review_source_invalid, review_source_conflict, review_pending) and changes nothing
    but a stored immutable copy. The due time never moves here. Without ``file``, an unchanged waiting version 2
    task also probes its sources once; a change reserves the next cycle (``pending`` without a SHA-256).
    """
    task = _continuous(data_dir, task_id)
    directory = task_directory(data_dir, task_id)
    with lock_ops(directory):
        _refuse_stopped(directory)
        ops = load_ops(directory) or new_ops(1, "ready")
        if ops["status"] not in _OPEN:
            raise ReviewError(f"A {ops['status']} task takes no review.", code="review_task_closed")
        name, ref, changed = _intake(directory, task, ops, file, clock)
        if changed:
            save_ops(directory, ops)
        elif name == "unchanged" and file is None and (ops["transition"] or {}).get("probe"):
            return _result("already_pending", ops, None)  # a probe already reserved the next cycle
        elif name == "unchanged" and file is None and probe_step(directory, ops, clock(), fetcher) == "changed":
            return _result("pending", ops, None)
        return _result(name, ops, ref)


def periodic_review(data_dir: Path, task_id: str, *, clock: Callable[[], datetime] = utc_now, fetcher=None) -> dict:
    """Run the due check of a waiting task: no file is read before the due time or while a source is pending.

    Returns {result} with not_waiting, not_due, already_pending, pending, no_change or probe_failed (the last two move
    the due time). A version 2 task without a changed or pending version probes its sources once (7B-4).
    """
    task = _continuous(data_dir, task_id)
    directory = task_directory(data_dir, task_id)
    with lock_ops(directory):
        _refuse_stopped(directory)
        ops = load_ops(directory)
        if ops is None or ops["status"] != "waiting_review":
            return {"result": "not_waiting"}
        if ops["pending_source"] is not None:
            return _result("already_pending", ops, ops["pending_source"])
        now = clock()
        if now < datetime.strptime(ops["next_review_at"], _FORMAT).replace(tzinfo=timezone.utc):
            return _result("not_due", ops, None)
        name, ref, changed = _intake(directory, task, ops, None, clock)
        if not changed:
            probed = probe_step(directory, ops, now, fetcher)
            if probed == "changed":
                return _result("pending", ops, None)
            name = "probe_failed" if probed == "probe_failed" else "no_change"
            ops.update(reason=name, next_review_at=due_time(format_utc(now), review_hours(task)))
        save_ops(directory, ops)
        return _result(name, ops, ref)


def _plain(ref):
    return {key: ref[key] for key in ("path", "sha256", "bytes")}


def _provenance(ref):
    """Return where a pending version came from (watch or manual, the original name, when it arrived)."""
    origin = ref.get("origin")
    if not origin:
        return None
    return {"kind": origin["kind"], "name": origin["name"], "received_at": ref["received_at"]}


def _transition(data_dir, task_id, task, directory, ops, clock):
    """Return the saved transition, or create it for the first cycle or a pending source; None when nothing starts."""
    if ops["transition"] is not None:
        return ops["transition"]
    last = ops["last_closed_cycle"]
    if ops["status"] == "ready" and ops["current_cycle"] == 1:
        if ops["pending_source"] is None:
            name, ref, _ = _intake(directory, task, ops, None, clock)  # the watched file at the first start
            if ref is None:
                return None
            ref = ops["pending_source"] or ref
        cycle, root, sha = 1, task_id, None
    elif ops["status"] == "waiting_review" and ops["pending_source"] is not None and last is not None:
        sha = InitialSubmission(directory, cycle=last).cycle_state()["single_cycle"]["report"]["sha256"]
        cycle, root = last + 1, str(uuid4())
    else:
        return None
    ref = ops["pending_source"] or ref
    ops["transition"] = {"cycle": cycle, "root_slice_id": root, "previous_report_sha256": sha,
                         "source": _plain(ref), "trigger": "new_information", "provenance": _provenance(ref)}
    save_ops(directory, ops)
    failpoint("ops.transition_saved")
    return ops["transition"]


def open_review_cycle(data_dir: Path, task_id: str, *, target: dict | None = None,
                      clock: Callable[[], datetime] = utc_now) -> dict | None:
    """Open the first cycle with its source, or cycle n+1 from a pending source; idempotent on resume.

    Persists the transition, prepares review-source.md and the origin, then replaces ops.json once (the source
    becomes consumed, the reservation is released). Returns the new ops, or None when no cycle starts.
    """
    task = _continuous(data_dir, task_id)
    directory = task_directory(data_dir, task_id)
    with lock_ops(directory):
        _refuse_stopped(directory)
        ops = load_ops(directory) or new_ops(1, "ready")
        transition = _transition(data_dir, task_id, task, directory, ops, clock)
        if transition is None:
            return None
        last = ops["last_closed_cycle"]
        if transition["cycle"] != (1 if last is None else last + 1):
            raise SubmissionError("The saved transition differs from the closed cycle.", code="cycle_transition_conflict")
        if last is not None:
            sha = InitialSubmission(directory, cycle=last).cycle_state()["single_cycle"]["report"]["sha256"]
            if transition["previous_report_sha256"] != sha:
                raise SubmissionError("The saved transition differs from the closed cycle.",
                                      code="cycle_transition_conflict")
        source = transition["source"]
        prepare_cycle_inputs(data_dir, task_id, transition["cycle"], transition["root_slice_id"],
                             source=source, trigger=transition["trigger"],
                             provenance=transition.get("provenance"), probe=transition.get("probe"))
        failpoint("ops.cycle_prepared")
        pending = ops["pending_source"]
        ops.update(current_cycle=transition["cycle"], status="active", reason=None, transition=None,
                   consumed_source=source or ops["consumed_source"],
                   pending_source=None if pending and source and pending["sha256"] == source["sha256"] else pending)
        if target is not None:
            ops["target"] = target
        save_ops(directory, ops)
        failpoint("ops.cycle_opened")
        return ops

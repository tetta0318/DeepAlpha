"""Phase 2: SQLite store (schema, migrations, transactions, compare-and-set).

Conventions
- UTC instants are stored as ISO-8601 strings, decimals as strings, JSON as text.
- Every write happens inside `Store.tx()`, which is `BEGIN IMMEDIATE`. State changes
  use `cas`/`transition_task`, which raise `StateConflict` when the expected state
  does not match, so a stale actor can never overwrite a newer decision.
- An attempt is *outstanding* while its phase is not `resolved` or `released`. A
  partial unique index allows at most one outstanding attempt per scope.
Public: Store, StateConflict, observation_to_dict, observation_from_dict. Imports core, interfaces and epoch only.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Iterable, Iterator, Mapping

from ..epoch import EpochId, from_storage, to_storage
from ..interfaces import (
    QuotaObservation,
    QuotaReadFailure,
    QuotaReadResult,
    WindowReading,
    WindowState,
    require_utc,
)

# ------------------------------------------------------------------- errors


class StoreError(Exception):
    pass


class StateConflict(StoreError):
    """The expected state did not match the stored state."""


class IdempotencyConflict(StoreError):
    """Same project and idempotency key, but a different immutable request."""


class InvalidTask(StoreError):
    """A task request failed validation (unknown dependency, cycle, bad payload...)."""


class SchemaError(StoreError):
    pass


# ----------------------------------------------------------------- constants

TERMINAL_TASK_STATES = frozenset({"succeeded", "failed", "cancelled", "expired"})
UNSUCCESSFUL_TERMINAL = frozenset({"failed", "cancelled", "expired"})

PREPARED, DISPATCHING, RUNNING, SETTLING, RESOLVED, RELEASED = (
    "prepared", "dispatching", "running", "settling", "resolved", "released",
)
OUTSTANDING_PHASES = (PREPARED, DISPATCHING, RUNNING, SETTLING)


class Rec(dict):
    """A dict with attribute access, used for decoded rows."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


# ------------------------------------------------------------------- codecs


def iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return require_utc(value).isoformat()


def parse_dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def req_dt(value: str) -> datetime:
    """A stored instant that must be present."""
    return datetime.fromisoformat(value)


def dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def loads(value: str | None, default: Any = None) -> Any:
    return default if value is None else json.loads(value)


def observation_to_dict(obs: QuotaObservation) -> dict:
    return {
        "observation_id": obs.observation_id,
        "scope_id": obs.scope_id,
        "mapping_revision": obs.mapping_revision,
        "requested_at": iso(obs.requested_at),
        "received_at": iso(obs.received_at),
        "requested_mono": obs.requested_mono,
        "received_mono": obs.received_mono,
        "credits": dict(obs.credits) if obs.credits is not None else None,
        "evidence": dict(obs.evidence),
        "windows": {
            k: {
                "key": w.key,
                "used_percent": str(w.used_percent),
                "used_bp": w.used_bp,
                "resets_at": iso(w.resets_at),
                "duration_mins": w.duration_mins,
                "epoch_id": to_storage(w.epoch_id),
                "state": w.state.value,
            }
            for k, w in obs.windows.items()
        },
    }


def observation_from_dict(d: Mapping[str, Any]) -> QuotaObservation:
    windows = {
        k: WindowReading(
            key=w["key"],
            used_percent=Decimal(w["used_percent"]),
            used_bp=w["used_bp"],
            resets_at=parse_dt(w["resets_at"]),
            duration_mins=w["duration_mins"],
            epoch_id=from_storage(w["epoch_id"]),
            state=WindowState(w["state"]),
        )
        for k, w in d["windows"].items()
    }
    return QuotaObservation(
        observation_id=d["observation_id"],
        scope_id=d["scope_id"],
        mapping_revision=d["mapping_revision"],
        requested_at=datetime.fromisoformat(d["requested_at"]),
        received_at=datetime.fromisoformat(d["received_at"]),
        requested_mono=d["requested_mono"],
        received_mono=d["received_mono"],
        windows=windows,
        credits=d.get("credits"),
        evidence=d.get("evidence") or {},
    )


def failure_to_dict(f: QuotaReadFailure) -> dict:
    return {
        "kind": f.kind.value, "scope_id": f.scope_id, "requested_at": iso(f.requested_at),
        "received_at": iso(f.received_at), "detail": f.detail, "retry_at": iso(f.retry_at),
    }


# ------------------------------------------------------------------- schema

_V1: tuple[str, ...] = (
    """CREATE TABLE scope (
        scope_id TEXT PRIMARY KEY,
        account_fingerprint TEXT,
        mapping_fingerprint TEXT,
        policy_revision TEXT NOT NULL,
        paused INTEGER NOT NULL DEFAULT 0,
        stopped INTEGER NOT NULL DEFAULT 0,
        verified INTEGER NOT NULL DEFAULT 1,
        provider_retry_json TEXT NOT NULL DEFAULT '{}',
        consecutive_read_failures INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE task (
        task_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_hash TEXT NOT NULL,
        workload_kind TEXT NOT NULL,
        workload_version INTEGER NOT NULL,
        payload_json TEXT NOT NULL,
        slices_json TEXT NOT NULL,
        priority INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        runnable_at TEXT NOT NULL,
        deadline TEXT,
        retry_json TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('queued','active','blocked','succeeded','failed','cancelled','expired')),
        checkpoint_json TEXT,
        checkpoint_revision INTEGER NOT NULL DEFAULT 0,
        thread_id TEXT,
        retry_at TEXT,
        failure_counts_json TEXT NOT NULL DEFAULT '{}',
        transient_failures INTEGER NOT NULL DEFAULT 0,
        started_turns INTEGER NOT NULL DEFAULT 0,
        waiting_since TEXT NOT NULL,
        eligible_wait_s REAL NOT NULL DEFAULT 0,
        eligible_since TEXT,
        queued_at TEXT NOT NULL,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        block_json TEXT,
        terminal_reason TEXT,
        finished_at TEXT,
        updated_at TEXT NOT NULL,
        UNIQUE (project_id, idempotency_key)
    )""",
    """CREATE TABLE dependency (
        task_id TEXT NOT NULL REFERENCES task(task_id),
        prerequisite_id TEXT NOT NULL REFERENCES task(task_id),
        PRIMARY KEY (task_id, prerequisite_id),
        CHECK (task_id <> prerequisite_id)
    )""",
    """CREATE TABLE task_transition (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL REFERENCES task(task_id),
        at TEXT NOT NULL,
        from_state TEXT,
        to_state TEXT NOT NULL,
        reason TEXT NOT NULL,
        attempt_id TEXT,
        detail_json TEXT
    )""",
    """CREATE TABLE attempt (
        attempt_id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES task(task_id),
        scope_id TEXT NOT NULL REFERENCES scope(scope_id),
        ordinal INTEGER NOT NULL,
        slice_name TEXT NOT NULL,
        slice_revision TEXT NOT NULL,
        project_revision TEXT NOT NULL,
        policy_revision TEXT NOT NULL,
        phase TEXT NOT NULL CHECK (phase IN ('prepared','dispatching','running','settling','resolved','released')),
        claim_day TEXT NOT NULL,
        claimed_at TEXT NOT NULL,
        checkpoint_revision INTEGER NOT NULL,
        admission_observation_id TEXT,
        baseline_observation_id TEXT,
        correlation_id TEXT,
        handle_json TEXT,
        turn_id TEXT,
        dispatch_deadline TEXT,
        turn_deadline TEXT,
        interrupt_requested INTEGER NOT NULL DEFAULT 0,
        terminal_status TEXT,
        terminal_at TEXT,
        result_json TEXT,
        settlement_state TEXT,
        recovery_reason TEXT,
        diagnostics_json TEXT NOT NULL DEFAULT '{}',
        updated_at TEXT NOT NULL,
        UNIQUE (task_id, ordinal)
    )""",
    """CREATE UNIQUE INDEX one_outstanding_attempt_per_scope ON attempt(scope_id)
       WHERE phase NOT IN ('resolved','released')""",
    """CREATE TABLE ledger (
        attempt_id TEXT PRIMARY KEY REFERENCES attempt(attempt_id),
        scope_id TEXT NOT NULL,
        claim_day TEXT NOT NULL,
        reserved_bp INTEGER NOT NULL CHECK (reserved_bp >= 0),
        charged_bp INTEGER CHECK (charged_bp IS NULL OR charged_bp >= 0),
        status TEXT NOT NULL CHECK (status IN ('reserved','settled','unavailable','reconciled','released')),
        evidence_json TEXT NOT NULL DEFAULT '{}',
        updated_at TEXT NOT NULL
    )""",
    "CREATE INDEX ledger_day ON ledger(scope_id, claim_day)",
    """CREATE TABLE observation (
        observation_id TEXT PRIMARY KEY,
        scope_id TEXT NOT NULL,
        mapping_revision TEXT,
        kind TEXT NOT NULL CHECK (kind IN ('observation','failure')),
        requested_at TEXT NOT NULL,
        received_at TEXT NOT NULL,
        payload_json TEXT NOT NULL
    )""",
    """CREATE TABLE decision (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        scope_id TEXT NOT NULL,
        at TEXT NOT NULL,
        policy_revision TEXT NOT NULL,
        action TEXT NOT NULL,
        reasons_json TEXT NOT NULL,
        observation_id TEXT,
        task_id TEXT,
        slice_name TEXT,
        next_check_at TEXT
    )""",
    """CREATE TABLE operator_event (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        scope_id TEXT NOT NULL,
        at TEXT NOT NULL,
        actor TEXT NOT NULL,
        expected_attempt_id TEXT,
        expected_policy_revision TEXT,
        operation TEXT NOT NULL,
        reason TEXT NOT NULL,
        evidence_json TEXT NOT NULL DEFAULT '{}'
    )""",
)

# Phase 4 (additive): decision detail, policy revisions, estimate catalog revisions and outcome samples.
_V2: tuple[str, ...] = (
    "ALTER TABLE decision ADD COLUMN detail_json TEXT",
    """CREATE TABLE policy_revision (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        scope_id TEXT NOT NULL,
        revision TEXT NOT NULL,
        config_json TEXT NOT NULL,
        config_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        actor TEXT NOT NULL,
        reason TEXT NOT NULL,
        migration INTEGER NOT NULL DEFAULT 0,
        UNIQUE (scope_id, revision)
    )""",
    """CREATE TABLE estimate_catalog (
        revision TEXT PRIMARY KEY,
        catalog_json TEXT NOT NULL,
        catalog_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        activated_seq INTEGER NOT NULL
    )""",
    """CREATE TABLE estimate_sample (
        sample_id TEXT PRIMARY KEY,
        recorded_at TEXT NOT NULL,
        workload_kind TEXT NOT NULL,
        workload_version INTEGER NOT NULL,
        slice_name TEXT NOT NULL,
        quota_mapping TEXT NOT NULL,
        execution_profile TEXT NOT NULL,
        catalog_revision TEXT NOT NULL,
        window_key TEXT NOT NULL,
        estimate_bp INTEGER NOT NULL,
        charged_bp INTEGER NOT NULL,
        settlement_status TEXT NOT NULL,
        overrun INTEGER NOT NULL,
        concurrent_use INTEGER NOT NULL DEFAULT 0,
        claimed_at TEXT NOT NULL,
        resolved_at TEXT NOT NULL
    )""",
    "CREATE INDEX estimate_sample_key ON estimate_sample(workload_kind, workload_version, slice_name,"
    " quota_mapping, execution_profile)",
)

# Time-window policy (additive): durable kickstart state, so a restart never kickstarts twice.
_V3: tuple[str, ...] = (
    """CREATE TABLE kickstart_state (
        scope_id TEXT PRIMARY KEY,
        fired INTEGER NOT NULL,
        attempt_id TEXT,
        idle_key TEXT,
        fired_at TEXT,
        cleared_at TEXT,
        kickstarts INTEGER NOT NULL DEFAULT 0
    )""",
)

# Kickstart retry accounting (additive): consecutive attempts, finish time and the run period they belong to.
_V4: tuple[str, ...] = (
    "ALTER TABLE kickstart_state ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE kickstart_state ADD COLUMN finished_at TEXT",
    "ALTER TABLE kickstart_state ADD COLUMN period TEXT",
)

MIGRATIONS: tuple[tuple[int, tuple[str, ...]], ...] = ((1, _V1), (2, _V2), (3, _V3), (4, _V4))
SCHEMA_VERSION = MIGRATIONS[-1][0]


# -------------------------------------------------------------------- store


class Store:
    def __init__(self, path: str | os.PathLike, *, readonly: bool = False) -> None:
        """`readonly` opens an existing database with SQLite `mode=ro`: no migration, no writes possible."""
        self.path = os.path.realpath(os.fspath(path))
        self.readonly = readonly
        if readonly:
            self.conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, isolation_level=None, timeout=10.0)
        else:
            self.conn = sqlite3.connect(self.path, isolation_level=None, timeout=10.0)
        self.conn.row_factory = sqlite3.Row
        self._in_tx = False
        if readonly:
            self.conn.execute("PRAGMA foreign_keys=ON")
            if self.schema_version() != SCHEMA_VERSION:
                self.conn.close()
                raise SchemaError("database schema is not current; run a mutating command to migrate it")
            return
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.migrate()

    def close(self) -> None:
        self.conn.close()

    # --- transactions
    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        if self._in_tx:
            raise StoreError("nested transaction")
        self.conn.execute("BEGIN IMMEDIATE")
        self._in_tx = True
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")
        finally:
            self._in_tx = False

    # --- migrations
    def migrate(self) -> None:
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        current = self.schema_version()
        if current > SCHEMA_VERSION:
            raise SchemaError(f"database schema {current} is newer than supported {SCHEMA_VERSION}")
        for version, statements in MIGRATIONS:
            if version <= current:
                continue
            with self.tx() as c:
                if c.execute("SELECT 1 FROM schema_version WHERE version=?", (version,)).fetchone():
                    continue  # another process migrated first
                for stmt in statements:
                    c.execute(stmt)
                c.execute("INSERT INTO schema_version VALUES (?, ?)",
                          (version, datetime.now(timezone.utc).isoformat()))

    def schema_version(self) -> int:
        try:
            row = self.conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
        except sqlite3.OperationalError:  # no schema_version table: an empty database
            return 0
        return row["v"] or 0

    # --- reads
    def one(self, sql: str, params: Iterable[Any] = ()) -> Rec | None:
        row = self.conn.execute(sql, tuple(params)).fetchone()
        return Rec(row) if row is not None else None

    def all(self, sql: str, params: Iterable[Any] = ()) -> list[Rec]:
        return [Rec(r) for r in self.conn.execute(sql, tuple(params)).fetchall()]

    # --- compare-and-set
    def cas(self, table: str, key_col: str, key: Any, expected: Mapping[str, Any], updates: Mapping[str, Any]) -> None:
        """UPDATE ... WHERE key AND expected columns; StateConflict if no row matched. Use inside `tx()`."""
        conds, params = [f"{key_col}=?"], [key]
        for col, val in expected.items():
            if val is None:
                conds.append(f"{col} IS NULL")
            elif isinstance(val, (tuple, list, set, frozenset)):
                conds.append(f"{col} IN ({','.join('?' * len(val))})")
                params.extend(val)
            else:
                conds.append(f"{col}=?")
                params.append(val)
        sets = ", ".join(f"{c}=?" for c in updates)
        cur = self.conn.execute(
            f"UPDATE {table} SET {sets} WHERE {' AND '.join(conds)}", (*updates.values(), *params)
        )
        if cur.rowcount != 1:
            raise StateConflict(f"{table} {key!r}: expected {dict(expected)!r} did not match")

    # --- scope
    def ensure_scope(self, scope_id: str, policy_revision: str, now: datetime, *,
                     account_fingerprint: str | None = None, mapping_fingerprint: str | None = None) -> Rec:
        with self.tx() as c:
            row = c.execute("SELECT * FROM scope WHERE scope_id=?", (scope_id,)).fetchone()
            if row is None:
                c.execute(
                    "INSERT INTO scope (scope_id, account_fingerprint, mapping_fingerprint, policy_revision, updated_at)"
                    " VALUES (?,?,?,?,?)",
                    (scope_id, account_fingerprint, mapping_fingerprint, policy_revision, iso(now)),
                )
            elif row["policy_revision"] != policy_revision:
                c.execute("UPDATE scope SET policy_revision=?, updated_at=? WHERE scope_id=?",
                          (policy_revision, iso(now), scope_id))
        return self.get_scope(scope_id)

    def get_scope(self, scope_id: str) -> Rec:
        row = self.one("SELECT * FROM scope WHERE scope_id=?", (scope_id,))
        if row is None:
            raise StoreError(f"unknown scope {scope_id!r}")
        return row

    def provider_retry_until(self, scope_id: str, now: datetime) -> datetime | None:
        parsed = [parse_dt(v) for v in loads(self.get_scope(scope_id).provider_retry_json, {}).values()]
        pending = [p for p in parsed if p is not None and p > now]
        return max(pending) if pending else None

    def set_provider_retry(self, scope_id: str, call_class: str, until: datetime, now: datetime) -> None:
        with self.tx() as c:
            row = c.execute("SELECT provider_retry_json FROM scope WHERE scope_id=?", (scope_id,)).fetchone()
            data = loads(row["provider_retry_json"], {})
            old = parse_dt(data.get(call_class))
            if old is None or until > old:
                data[call_class] = iso(until)
            c.execute("UPDATE scope SET provider_retry_json=?, updated_at=? WHERE scope_id=?",
                      (dumps(data), iso(now), scope_id))

    def note_read(self, scope_id: str, ok: bool, now: datetime) -> None:
        with self.tx() as c:
            if ok:
                c.execute("UPDATE scope SET consecutive_read_failures=0, updated_at=? WHERE scope_id=?",
                          (iso(now), scope_id))
            else:
                c.execute("UPDATE scope SET consecutive_read_failures=consecutive_read_failures+1, updated_at=?"
                          " WHERE scope_id=?", (iso(now), scope_id))

    # --- observations and decisions
    def save_observation(self, scope_id: str, result: QuotaReadResult) -> str:
        if isinstance(result, QuotaObservation):
            oid, kind, payload = result.observation_id, "observation", observation_to_dict(result)
            mapping = result.mapping_revision
        else:
            oid = f"failure-{result.scope_id}-{iso(result.received_at)}-{result.kind.value}"
            kind, payload, mapping = "failure", failure_to_dict(result), None
        with self.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO observation VALUES (?,?,?,?,?,?,?)",
                (oid, scope_id, mapping, kind, iso(result.requested_at), iso(result.received_at), dumps(payload)),
            )
        return oid

    def load_observation(self, observation_id: str | None) -> QuotaObservation | None:
        if observation_id is None:
            return None
        row = self.one("SELECT * FROM observation WHERE observation_id=?", (observation_id,))
        if row is None or row.kind != "observation":
            return None
        return observation_from_dict(json.loads(row.payload_json))

    def record_decision(self, scope_id: str, now: datetime, decision: Any, detail: Mapping[str, Any] | None = None) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO decision (scope_id, at, policy_revision, action, reasons_json, observation_id, task_id,"
                " slice_name, next_check_at, detail_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (scope_id, iso(now), decision.policy_revision, decision.action.value,
                 dumps([r.value for r in decision.reasons]), decision.observation_id, decision.task_id,
                 decision.slice_name, iso(decision.next_check_at), dumps(detail) if detail is not None else None),
            )

    def operator_event(self, c: sqlite3.Connection, scope_id: str, now: datetime, actor: str, operation: str,
                       reason: str, *, attempt_id: str | None = None, policy_revision: str | None = None,
                       evidence: Mapping[str, Any] | None = None) -> None:
        c.execute(
            "INSERT INTO operator_event (scope_id, at, actor, expected_attempt_id, expected_policy_revision,"
            " operation, reason, evidence_json) VALUES (?,?,?,?,?,?,?,?)",
            (scope_id, iso(now), actor, attempt_id, policy_revision, operation, reason, dumps(evidence or {})),
        )

    # --- kickstart state
    def kickstart_fired(self, scope_id: str) -> bool:
        row = self.one("SELECT fired FROM kickstart_state WHERE scope_id=?", (scope_id,))
        return bool(row and row.fired)

    def kickstart_row(self, scope_id: str) -> Rec | None:
        return self.one("SELECT * FROM kickstart_state WHERE scope_id=?", (scope_id,))

    def mark_kickstart_fired(self, c: sqlite3.Connection, scope_id: str, now: datetime, attempt_id: str,
                             idle_key: str | None, period: EpochId | None = None) -> None:
        """Record, inside the dispatch-intent transaction, that a kickstart may now be on its way.

        Counts the attempt; a different run period (weekly epoch) starts the count again.
        """
        row = c.execute("SELECT attempts, period FROM kickstart_state WHERE scope_id=?", (scope_id,)).fetchone()
        prior = 0
        if row is not None:
            stored = from_storage(row["period"])
            if stored == period or (stored is not None and stored.same_as(period)):
                prior = int(row["attempts"])
        c.execute(
            "INSERT INTO kickstart_state (scope_id, fired, attempt_id, idle_key, fired_at, kickstarts, attempts,"
            " finished_at, period) VALUES (?,1,?,?,?,1,?,NULL,?) ON CONFLICT(scope_id) DO UPDATE SET fired=1,"
            " attempt_id=excluded.attempt_id, idle_key=excluded.idle_key, fired_at=excluded.fired_at,"
            " kickstarts=kickstarts+1, attempts=excluded.attempts, finished_at=NULL, period=excluded.period",
            (scope_id, attempt_id, idle_key, iso(now), prior + 1, to_storage(period)))

    def finish_kickstart(self, scope_id: str, attempt_id: str, now: datetime) -> None:
        """The kickstart attempt resolved: the retry timer starts."""
        with self.tx() as c:
            c.execute("UPDATE kickstart_state SET finished_at=? WHERE scope_id=? AND attempt_id=? AND fired=1",
                      (iso(now), scope_id, attempt_id))

    def release_kickstart(self, scope_id: str, attempt_id: str, now: datetime) -> None:
        """The attempt ended without a turn starting (definite non-dispatch): allow another kickstart now."""
        with self.tx() as c:
            c.execute("UPDATE kickstart_state SET fired=0, cleared_at=? WHERE scope_id=? AND attempt_id=? AND fired=1",
                      (iso(now), scope_id, attempt_id))

    def clear_kickstart(self, scope_id: str, now: datetime) -> bool:
        """An ACTIVE short window was observed: forget the mark and the consecutive-attempt count."""
        row = self.kickstart_row(scope_id)
        if row is None or not (row.fired or row.attempts):
            return False
        with self.tx() as c:
            c.execute("UPDATE kickstart_state SET fired=0, attempts=0, finished_at=NULL, cleared_at=? WHERE scope_id=?",
                      (iso(now), scope_id))
        return True

    # --- ledger / attempts
    def ledger_totals(self, scope_id: str, claim_day: date) -> tuple[int, int]:
        """(charged_bp of settled entries, reserved_bp of unsettled entries) for a claim day."""
        row = self.conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN status IN ('settled','unavailable','reconciled') THEN charged_bp ELSE 0 END),0) AS c,"
            " COALESCE(SUM(CASE WHEN status='reserved' THEN reserved_bp ELSE 0 END),0) AS r"
            " FROM ledger WHERE scope_id=? AND claim_day=?",
            (scope_id, claim_day.isoformat()),
        ).fetchone()
        return int(row["c"]), int(row["r"])

    def outstanding_attempt(self, scope_id: str) -> Rec | None:
        return self.one("SELECT * FROM attempt WHERE scope_id=? AND phase NOT IN ('resolved','released')", (scope_id,))

    def get_attempt(self, attempt_id: str) -> Rec:
        row = self.one("SELECT * FROM attempt WHERE attempt_id=?", (attempt_id,))
        if row is None:
            raise StoreError(f"unknown attempt {attempt_id!r}")
        return row

    def get_ledger(self, attempt_id: str) -> Rec | None:
        return self.one("SELECT * FROM ledger WHERE attempt_id=?", (attempt_id,))

    def require_ledger(self, attempt_id: str) -> Rec:
        row = self.get_ledger(attempt_id)
        if row is None:
            raise StoreError(f"no ledger entry for attempt {attempt_id!r}")
        return row

    # --- task transitions
    def transition_task(self, c: sqlite3.Connection, task_id: str, to_state: str, reason: str, now: datetime, *,
                        expected_from: str | tuple[str, ...], attempt_id: str | None = None,
                        updates: Mapping[str, Any] | None = None, detail: Mapping[str, Any] | None = None) -> None:
        """CAS the task state, apply column updates and append the transition history row."""
        row = c.execute("SELECT state FROM task WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise StateConflict(f"unknown task {task_id!r}")
        exp = (expected_from,) if isinstance(expected_from, str) else tuple(expected_from)
        if row["state"] not in exp:
            raise StateConflict(f"task {task_id!r} is {row['state']!r}, expected one of {exp}")
        cols = dict(updates or {})
        cols["state"] = to_state
        cols["updated_at"] = iso(now)
        if to_state == "queued":
            cols.setdefault("queued_at", iso(now))
        if to_state in TERMINAL_TASK_STATES:
            cols["finished_at"] = iso(now)
            cols["terminal_reason"] = reason
        sets = ", ".join(f"{k}=?" for k in cols)
        c.execute(f"UPDATE task SET {sets} WHERE task_id=?", (*cols.values(), task_id))
        c.execute(
            "INSERT INTO task_transition (task_id, at, from_state, to_state, reason, attempt_id, detail_json)"
            " VALUES (?,?,?,?,?,?,?)",
            (task_id, iso(now), row["state"], to_state, reason, attempt_id, dumps(detail) if detail else None),
        )

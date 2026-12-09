"""Phase 4: persisted policy revisions and the idle policy migration.

A policy is validated (by `config.policy_from_json`) and written to `policy_revision` before it
becomes the scope's active revision; `Store`/`lifecycle.claim` already refuse a claim whose policy
revision is not the scope's active one. Rules enforced here, in one transaction:

- A revision label is immutable: reusing a label with different content is refused.
- Changing the scope identity, the window mapping (mapping revision, weekly window key, governing
  window keys) or the policy timezone is a *guarded* change. `apply_policy` always refuses it;
  only `migrate_policy` (idle: no outstanding attempt) performs it and records an operator event
  that documents the ledger cutover.
- Ledger cutover: ledger rows are never rewritten. The event records the current-day totals under
  the old policy. A scope-identity change relabels the tasks to the new scope and leaves the old
  scope's ledger behind, so the new scope's daily total starts empty.
Public: apply_policy, migrate_policy, current_policy. May import core and interfaces.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

from .config import policy_from_json, policy_to_json
from ..core.policy import PolicyConfig, local_day
from ..core.store import Rec, Store, StoreError, dumps, iso


class PolicyRefused(StoreError):
    """A policy change was refused. `code` is machine-stable; `detail` carries evidence."""

    def __init__(self, code: str, message: str, detail: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code, self.detail = code, dict(detail or {})


def policy_hash(policy: PolicyConfig) -> str:
    return hashlib.sha256(dumps(policy_to_json(policy)).encode()).hexdigest()


def guarded_changes(old: PolicyConfig, new: PolicyConfig) -> list[str]:
    changed = []
    if old.scope_id != new.scope_id:
        changed.append("scope_id")
    if (old.mapping_revision, old.weekly_window_key, old.window_keys) != \
            (new.mapping_revision, new.weekly_window_key, new.window_keys):
        changed.append("window_mapping")
    if old.timezone != new.timezone:
        changed.append("timezone")
    return changed


@dataclass(frozen=True)
class PolicyState:
    scope_id: str | None
    active_revision: str | None
    active: PolicyConfig | None
    revisions: tuple[str, ...]


def _scopes(store: Store) -> list[Rec]:
    return store.all("SELECT * FROM scope ORDER BY scope_id")


def current_policy(store: Store) -> PolicyState:
    """The instance's persisted active policy (one scope per instance database)."""
    scopes = _scopes(store)
    if len(scopes) > 1:
        # a past scope-identity migration leaves the old scope row behind; the active scope has the newest policy row
        newest = store.one("SELECT scope_id FROM policy_revision ORDER BY seq DESC LIMIT 1")
        scopes = [s for s in scopes if newest and s.scope_id == newest.scope_id] or scopes[:1]
    if not scopes:
        return PolicyState(None, None, None, ())
    scope = scopes[0]
    row = store.one("SELECT * FROM policy_revision WHERE scope_id=? AND revision=?", (scope.scope_id, scope.policy_revision))
    revs = tuple(r.revision for r in store.all("SELECT revision FROM policy_revision WHERE scope_id=? ORDER BY seq",
                                              (scope.scope_id,)))
    active = policy_from_json(json.loads(row.config_json)) if row is not None else None
    return PolicyState(scope.scope_id, scope.policy_revision, active, revs)


def outstanding_attempts(store: Store) -> list[Rec]:
    return store.all("SELECT attempt_id, task_id, phase FROM attempt WHERE phase NOT IN ('resolved','released')")


def ledger_today(store: Store, scope_id: str, policy: PolicyConfig, now: datetime) -> dict[str, Any]:
    day = local_day(policy, now).isoformat()
    rows = store.all("SELECT status, reserved_bp, charged_bp FROM ledger WHERE scope_id=? AND claim_day=?", (scope_id, day))
    charged = sum(r.charged_bp or 0 for r in rows if r.status in ("settled", "unavailable", "reconciled"))
    reserved = sum(r.reserved_bp for r in rows if r.status == "reserved")
    return {"day": day, "entries": len(rows), "charged_bp": charged, "reserved_bp": reserved}


def apply_policy(store: Store, policy: PolicyConfig, now: datetime, *, actor: str = "run",
                 reason: str = "configuration") -> dict[str, Any]:
    """Validate-and-persist `policy` as the active revision, or refuse. Never performs a guarded change."""
    state = current_policy(store)
    new_json, digest = dumps(policy_to_json(policy)), policy_hash(policy)
    if state.scope_id is None:  # a fresh instance: the first revision is not a migration
        with store.tx() as c:
            c.execute("INSERT INTO policy_revision (scope_id, revision, config_json, config_hash, created_at, actor,"
                      " reason, migration) VALUES (?,?,?,?,?,?,?,0)",
                      (policy.scope_id, policy.revision, new_json, digest, iso(now), actor, "initial"))
        store.ensure_scope(policy.scope_id, policy.revision, now)
        return {"status": "initial", "revision": policy.revision, "previous": None}
    existing = store.one("SELECT * FROM policy_revision WHERE scope_id=? AND revision=?", (state.scope_id, policy.revision))
    if existing is not None and existing.config_hash != digest and policy.scope_id == state.scope_id:
        raise PolicyRefused("policy_revision_content_changed",
                            f"policy revision {policy.revision!r} already exists with different content; use a new revision label")
    old = state.active
    if old is None:
        raise PolicyRefused("policy_state_inconsistent", "the active policy revision is not recorded; run migrate-policy")
    changed = guarded_changes(old, policy)
    if changed:
        raise PolicyRefused(
            "policy_migration_required",
            f"changing {', '.join(changed)} requires `scheduler migrate-policy` on an idle instance",
            {"changed": changed, "outstanding_attempts": [a.attempt_id for a in outstanding_attempts(store)],
             "ledger_today": ledger_today(store, state.scope_id, old, now)})
    if state.active_revision == policy.revision and existing is not None:
        return {"status": "unchanged", "revision": policy.revision, "previous": policy.revision}
    with store.tx() as c:
        if existing is None:
            c.execute("INSERT INTO policy_revision (scope_id, revision, config_json, config_hash, created_at, actor,"
                      " reason, migration) VALUES (?,?,?,?,?,?,?,0)",
                      (state.scope_id, policy.revision, new_json, digest, iso(now), actor, reason))
        c.execute("UPDATE scope SET policy_revision=?, updated_at=? WHERE scope_id=?",
                  (policy.revision, iso(now), state.scope_id))
        store.operator_event(c, state.scope_id, now, actor, "policy_revision", reason,
                             policy_revision=policy.revision, evidence={"previous": state.active_revision})
    return {"status": "applied", "revision": policy.revision, "previous": state.active_revision}


def migrate_policy(store: Store, policy: PolicyConfig, now: datetime, *, actor: str, reason: str) -> dict[str, Any]:
    """Idle migration: requires no outstanding attempt; records the ledger cutover as an operator event."""
    state = current_policy(store)
    if state.scope_id is None or state.active is None:
        raise PolicyRefused("nothing_to_migrate", "the instance has no persisted policy yet; run any command first")
    old = state.active
    outstanding = outstanding_attempts(store)
    if outstanding:
        raise PolicyRefused("attempts_outstanding", "policy migration requires no outstanding attempts",
                            {"outstanding_attempts": [a.attempt_id for a in outstanding]})
    existing = store.one("SELECT * FROM policy_revision WHERE scope_id=? AND revision=?", (state.scope_id, policy.revision))
    if existing is not None and existing.config_hash != policy_hash(policy):
        raise PolicyRefused("policy_revision_content_changed",
                            f"policy revision {policy.revision!r} already exists with different content")
    if policy.revision == state.active_revision:
        raise PolicyRefused("nothing_to_migrate", "the configured policy revision is already active")
    cutover = ledger_today(store, state.scope_id, old, now)
    changed = guarded_changes(old, policy)
    evidence = {"from_revision": state.active_revision, "to_revision": policy.revision, "changed": changed,
                "ledger_cutover": {**cutover, "scope_id": state.scope_id, "old_timezone": old.timezone,
                                   "rows_rewritten": False}}
    with store.tx() as c:
        if existing is None:
            c.execute("INSERT INTO policy_revision (scope_id, revision, config_json, config_hash, created_at, actor,"
                      " reason, migration) VALUES (?,?,?,?,?,?,?,1)",
                      (policy.scope_id, policy.revision, dumps(policy_to_json(policy)), policy_hash(policy), iso(now),
                       actor, reason))
        store.operator_event(c, state.scope_id, now, actor, "policy_migration", reason,
                             policy_revision=policy.revision, evidence=evidence)
        if policy.scope_id != state.scope_id:
            old_scope = Rec(c.execute("SELECT * FROM scope WHERE scope_id=?", (state.scope_id,)).fetchone())
            if c.execute("SELECT 1 FROM scope WHERE scope_id=?", (policy.scope_id,)).fetchone() is None:
                c.execute("INSERT INTO scope (scope_id, account_fingerprint, mapping_fingerprint, policy_revision, paused,"
                          " stopped, verified, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                          (policy.scope_id, old_scope.account_fingerprint, old_scope.mapping_fingerprint,
                           policy.revision, old_scope.paused, 0, old_scope.verified, iso(now)))
            c.execute("UPDATE task SET scope_id=? WHERE scope_id=?", (policy.scope_id, state.scope_id))
            store.operator_event(c, policy.scope_id, now, actor, "policy_migration", reason,
                                 policy_revision=policy.revision, evidence=evidence)
        else:
            c.execute("UPDATE scope SET policy_revision=?, updated_at=? WHERE scope_id=?",
                      (policy.revision, iso(now), state.scope_id))
    return {"status": "migrated", **evidence}

"""Phase 4: the fixed estimate catalog, outcome samples, the overrun report and candidate replay.

The catalog maps `(workload, workload version, slice class, quota mapping, execution profile)` to
fixed per-window estimates (bp) under a versioned *catalog revision*. A revision label is immutable.
Estimates are copied into a task when it is enqueued, so a new revision affects tasks enqueued after
it was activated.

Outcome samples are anonymized (no task id, project, payload or attempt id: only a one-way sample
id) and carry the exact key, the weekly estimate, the charge, the settlement status and flags. The
report suggests *raises* after repeated trustworthy overruns and *reductions* only from enough
trustworthy samples for the exact key. Suggestions are advisory: nothing in the scheduler ever
changes an estimate by itself (no unattended decreases in v1).

Trustworthy sample: settled from a same-epoch meter delta, not reconciled by an operator, not
unavailable/unknown, and not marked as concurrent use. v1 cannot detect manual concurrent use
automatically: the operator marks intervals (`scheduler estimates mark-concurrent`). Whole-account
deltas can still include unmarked manual usage, so reductions always carry that caveat.
Public: estimates_report, build_catalog, record_sample, replay_candidate. May import core, workloads and interfaces.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Iterable, Mapping

from .config import WINDOW_KEYS
from ..core.store import Rec, Store, StoreError, dumps, iso
from ..workloads.registry import SliceDef

Key = tuple[str, int, str, str, str]  # workload, version, slice, quota mapping, execution profile

MIN_RAISE_OVERRUNS = 2
MIN_REDUCTION_SAMPLES = 10
RAISE_ROUND_BP = 10
REDUCTION_HEADROOM = 1.25  # suggested reduction keeps 25% above the largest trustworthy charge
TRUSTED_STATUS = "settled"


class CatalogError(ValueError):
    """The estimate catalog is malformed or inconsistent with the instance."""


class CatalogRefused(StoreError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def key_to_json(key: Key) -> dict[str, Any]:
    return {"workload": key[0], "workload_version": key[1], "slice": key[2], "quota_mapping": key[3],
            "execution_profile": key[4]}


def key_label(key: Key) -> str:
    return f"{key[0]}@{key[1]}/{key[2]}/{key[3]}/{key[4]}"


@dataclass(frozen=True)
class Catalog:
    revision: str
    entries: Mapping[Key, Mapping[str, int]]

    def to_json(self) -> dict[str, Any]:
        return {"catalog_revision": self.revision,
                "entries": [{**key_to_json(k), "estimates_bp": dict(sorted(v.items()))}
                            for k, v in sorted(self.entries.items())]}

    def content_hash(self) -> str:
        return hashlib.sha256(dumps(self.to_json()).encode()).hexdigest()

    def estimate(self, key: Key) -> Mapping[str, int] | None:
        return self.entries.get(key)


def _entry_key(raw: Any, where: str) -> Key:
    if not isinstance(raw, dict):
        raise CatalogError(f"{where} must be an object")
    allowed = {"workload", "workload_version", "slice", "quota_mapping", "execution_profile", "estimates_bp"}
    if set(raw) != allowed:
        raise CatalogError(f"{where}: keys must be exactly {sorted(allowed)}")
    for k in ("workload", "slice", "quota_mapping", "execution_profile"):
        if not isinstance(raw[k], str) or not raw[k]:
            raise CatalogError(f"{where}.{k} must be a non-empty string")
    v = raw["workload_version"]
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        raise CatalogError(f"{where}.workload_version must be a positive integer")
    return (raw["workload"], v, raw["slice"], raw["quota_mapping"], raw["execution_profile"])


def parse_catalog(data: Any) -> Catalog:
    if not isinstance(data, dict) or set(data) != {"catalog_revision", "entries"}:
        raise CatalogError("catalog must be an object with exactly catalog_revision and entries")
    rev = data["catalog_revision"]
    if not isinstance(rev, str) or not rev.strip():
        raise CatalogError("catalog_revision must be a non-empty string")
    if not isinstance(data["entries"], list) or not data["entries"]:
        raise CatalogError("entries must be a non-empty list")
    entries: dict[Key, dict[str, int]] = {}
    for i, raw in enumerate(data["entries"]):
        key = _entry_key(raw, f"entries[{i}]")
        est = raw["estimates_bp"]
        if not isinstance(est, dict) or not est:
            raise CatalogError(f"entries[{i}].estimates_bp must be a non-empty object")
        for w, val in est.items():
            if w not in WINDOW_KEYS:
                raise CatalogError(f"entries[{i}].estimates_bp: unknown window {w!r}")
            if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                raise CatalogError(f"entries[{i}].estimates_bp.{w} must be a positive integer")
        if key in entries:
            raise CatalogError(f"entries[{i}]: duplicate key {key_label(key)}")
        entries[key] = dict(est)
    return Catalog(rev, entries)


def load_catalog(path: str) -> Catalog:
    try:
        with open(path, encoding="utf-8") as fh:
            return parse_catalog(json.load(fh))
    except OSError as exc:
        raise CatalogError(f"cannot read catalog {path!r}: {exc.strerror}") from exc
    except json.JSONDecodeError as exc:
        raise CatalogError(f"catalog is not valid JSON: {exc.msg}") from exc


def build_catalog(defaults: Mapping[tuple[str, int], Mapping[str, SliceDef]], mapping: str, execution_label: str,
                  window_keys: Iterable[str], supplied: Catalog | None) -> tuple[Catalog, dict[tuple[str, int], dict[str, SliceDef]]]:
    """Effective catalog (defaults overlaid by `supplied`) and the slice catalogs it implies per workload."""
    needed = set(window_keys)
    entries: dict[Key, dict[str, int]] = {}
    for (kind, version), slices in defaults.items():
        for name, sd in slices.items():
            entries[(kind, version, name, mapping, execution_label)] = dict(sd.estimates_bp)
    if supplied is not None:
        for key, est in supplied.entries.items():
            active = key[3] == mapping and key[4] == execution_label and (key[0], key[1]) in defaults
            if active and key[2] not in defaults[(key[0], key[1])]:
                raise CatalogError(f"catalog entry {key_label(key)}: slice is not in the workload's slice catalog")
            entries[key] = dict(est)
    slices_out: dict[tuple[str, int], dict[str, SliceDef]] = {}
    for (kind, version), slices in defaults.items():
        out = {}
        for name, sd in slices.items():
            est = entries[(kind, version, name, mapping, execution_label)]
            if not needed <= set(est):
                raise CatalogError(f"estimate for {kind}@{version}/{name} must cover windows {sorted(needed)}")
            out[name] = replace(sd, estimates_bp={w: est[w] for w in est})
        slices_out[(kind, version)] = out
    if supplied is not None:
        revision = supplied.revision
    else:
        revision = "builtin-" + Catalog("x", entries).content_hash()[:8]
    return Catalog(revision, entries), slices_out


# ------------------------------------------------------------ catalog revisions


def decreases(old: Catalog | None, new: Catalog) -> list[str]:
    if old is None:
        return []
    out = []
    for key, est in new.entries.items():
        prev = old.entries.get(key)
        if prev and any(est.get(w, prev[w]) < prev[w] for w in prev):
            out.append(key_label(key))
    return sorted(out)


def active_catalog(store: Store) -> Catalog | None:
    row = store.one("SELECT * FROM estimate_catalog ORDER BY activated_seq DESC LIMIT 1")
    return parse_catalog(json.loads(row.catalog_json)) if row is not None else None


def activate_catalog(store: Store, catalog: Catalog, scope_id: str, now: datetime, *, actor: str = "operator") -> dict[str, Any]:
    """Persist and activate a catalog revision. A label is immutable; decreases are recorded, never silent."""
    digest = catalog.content_hash()
    previous = active_catalog(store)
    with store.tx() as c:
        row = c.execute("SELECT * FROM estimate_catalog WHERE revision=?", (catalog.revision,)).fetchone()
        top = c.execute("SELECT COALESCE(MAX(activated_seq),0) AS n FROM estimate_catalog").fetchone()["n"]
        if row is not None and row["catalog_hash"] != digest:
            raise CatalogRefused("estimate_catalog_content_changed",
                                 f"catalog revision {catalog.revision!r} already exists with different content; "
                                 "use a new catalog_revision")
        if row is not None and row["activated_seq"] == top:
            return {"status": "unchanged", "revision": catalog.revision, "decreases": []}
        dec = decreases(previous, catalog)
        if row is None:
            c.execute("INSERT INTO estimate_catalog VALUES (?,?,?,?,?)",
                      (catalog.revision, dumps(catalog.to_json()), digest, iso(now), top + 1))
        else:
            c.execute("UPDATE estimate_catalog SET activated_seq=? WHERE revision=?", (top + 1, catalog.revision))
        store.operator_event(c, scope_id, now, actor, "estimate_catalog", f"activate {catalog.revision}",
                             evidence={"revision": catalog.revision, "previous": getattr(previous, "revision", None),
                                       "decreases": dec})
    return {"status": "activated", "revision": catalog.revision, "decreases": dec}


# ---------------------------------------------------------------------- samples


def record_sample(store: Store, attempt_id: str, *, quota_mapping: str, execution_profile: str, catalog_revision: str,
                  window_key: str | None) -> bool:
    """Record one anonymized outcome sample for a resolved attempt. Idempotent. True when newly recorded."""
    if window_key is None:
        return False
    att = store.get_attempt(attempt_id)
    led = store.get_ledger(attempt_id)
    if att.phase != "resolved" or att.terminal_status is None or led is None \
            or led.status not in ("settled", "unavailable", "reconciled"):
        return False
    task = store.one("SELECT workload_kind, workload_version FROM task WHERE task_id=?", (att.task_id,))
    if task is None:
        return False
    sample_id = hashlib.sha256(("sample:" + attempt_id).encode()).hexdigest()[:24]
    charged = int(led.charged_bp or 0)
    overrun = int(led.status in ("settled", "reconciled") and charged > led.reserved_bp)
    with store.tx() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO estimate_sample (sample_id, recorded_at, workload_kind, workload_version, slice_name,"
            " quota_mapping, execution_profile, catalog_revision, window_key, estimate_bp, charged_bp, settlement_status,"
            " overrun, concurrent_use, claimed_at, resolved_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?)",
            (sample_id, att.updated_at, task.workload_kind, task.workload_version, att.slice_name, quota_mapping,
             execution_profile, catalog_revision, window_key, led.reserved_bp, charged, led.status, overrun,
             att.claimed_at, att.updated_at))
        return cur.rowcount == 1


def mark_concurrent(store: Store, scope_id: str, since: datetime, until: datetime, reason: str, now: datetime,
                    actor: str) -> int:
    """Mark samples whose attempt overlapped [since, until] as known concurrent use."""
    with store.tx() as c:
        cur = c.execute("UPDATE estimate_sample SET concurrent_use=1 WHERE claimed_at<=? AND resolved_at>=?",
                        (iso(until), iso(since)))
        store.operator_event(c, scope_id, now, actor, "estimate_concurrent_use", reason,
                             evidence={"since": iso(since), "until": iso(until), "samples": cur.rowcount})
        return cur.rowcount


def sample_rows(store: Store) -> list[Rec]:
    return store.all("SELECT * FROM estimate_sample ORDER BY recorded_at, sample_id")


def _ceil_to(value: float, step: int) -> int:
    n = int(value)
    n += 0 if n == value else 1
    return ((n + step - 1) // step) * step


def trusted(row: Mapping[str, Any]) -> bool:
    return row["settlement_status"] == TRUSTED_STATUS and not row["concurrent_use"]


def _row_key(r: Mapping[str, Any]) -> Key:
    return (r["workload_kind"], r["workload_version"], r["slice_name"], r["quota_mapping"], r["execution_profile"])


def _group(rows: Iterable[Mapping[str, Any]]) -> dict[Key, list[Mapping[str, Any]]]:
    out: dict[Key, list[Mapping[str, Any]]] = {}
    for r in rows:
        out.setdefault(_row_key(r), []).append(r)
    return out


def summarize_key(key: Key, rows: list[Mapping[str, Any]], current: Mapping[str, int] | None, window_key: str, *,
                  min_raise_overruns: int = MIN_RAISE_OVERRUNS,
                  min_reduction_samples: int = MIN_REDUCTION_SAMPLES) -> dict[str, Any]:
    est = (current or {}).get(window_key)
    if est is None:
        est = rows[-1]["estimate_bp"] if rows else None
    good = [r for r in rows if trusted(r)]
    excluded = {
        "unknown_settlement": sum(r["settlement_status"] == "unavailable" for r in rows),
        "operator_reconciled": sum(r["settlement_status"] == "reconciled" for r in rows),
        "concurrent_use": sum(bool(r["concurrent_use"]) and r["settlement_status"] == TRUSTED_STATUS for r in rows),
    }
    over_all = [r for r in rows if r["charged_bp"] > (est if est is not None else r["estimate_bp"])
                and r["settlement_status"] in ("settled", "reconciled")]
    over_trusted = [r for r in good if r["charged_bp"] > (est if est is not None else r["estimate_bp"])]
    max_trusted = max((r["charged_bp"] for r in good), default=None)
    suggestion: dict[str, Any] = {"kind": "none", "applied": False}
    if est is not None and len(over_trusted) >= min_raise_overruns:
        top = max(r["charged_bp"] for r in over_trusted)
        suggestion = {"kind": "raise", "suggested_bp": _ceil_to(top, RAISE_ROUND_BP), "applied": False,
                      "reason": f"{len(over_trusted)} trustworthy overruns (threshold {min_raise_overruns})"}
    elif est is not None and len(good) >= min_reduction_samples and not over_trusted:
        cand = _ceil_to(max_trusted * REDUCTION_HEADROOM, RAISE_ROUND_BP)
        if cand < est:
            suggestion = {"kind": "reduce", "suggested_bp": cand, "applied": False, "requires_replay": True,
                          "reason": f"{len(good)} trustworthy samples, none above the estimate; largest {max_trusted}",
                          "caveat": "whole-account deltas can include unmarked manual usage; replay before activating"}
    elif est is not None and len(good) < min_reduction_samples and not over_trusted:
        suggestion = {"kind": "none", "applied": False,
                      "reason": f"{len(good)} of {min_reduction_samples} trustworthy samples needed to evaluate a reduction"}
    return {**key_to_json(key), "window": window_key, "current_estimate_bp": est, "samples": len(rows),
            "trustworthy_samples": len(good), "excluded": excluded, "overruns": len(over_all),
            "trustworthy_overruns": len(over_trusted),
            "max_charged_bp": max((r["charged_bp"] for r in rows), default=None), "max_trustworthy_charged_bp": max_trusted,
            "suggestion": suggestion}


def estimates_report(rows: list[Mapping[str, Any]], catalog: Catalog | None, window_key: str, **thresholds: int) -> dict[str, Any]:
    keys = []
    grouped = _group(rows)
    for key in sorted(set(grouped) | set(catalog.entries if catalog else ())):
        cur = catalog.estimate(key) if catalog else None
        if key not in grouped and cur is None:
            continue
        keys.append(summarize_key(key, grouped.get(key, []), cur, window_key, **thresholds))
    return {"catalog_revision": catalog.revision if catalog else None, "window": window_key, "keys": keys,
            "suggestions": [k for k in keys if k["suggestion"]["kind"] in ("raise", "reduce")],
            "policy": {"min_raise_overruns": thresholds.get("min_raise_overruns", MIN_RAISE_OVERRUNS),
                       "min_reduction_samples": thresholds.get("min_reduction_samples", MIN_REDUCTION_SAMPLES),
                       "unattended_decreases": False}}


def replay_catalog(rows: list[Mapping[str, Any]], current: Catalog | None, candidate: Catalog, window_key: str) -> dict[str, Any]:
    """Evaluate candidate estimates on samples. Read-only: never activates the candidate."""
    grouped = _group(rows)
    out = []
    for key, est in sorted(candidate.entries.items()):
        if key not in grouped or window_key not in est:
            continue
        rs = grouped[key]
        cand = est[window_key]
        cur = (current.estimate(key) or {}).get(window_key) if current else None
        good = [r for r in rs if trusted(r)]
        over_cand = sum(r["charged_bp"] > cand for r in good)
        over_cur = sum(r["charged_bp"] > cur for r in good) if cur is not None else None
        out.append({**key_to_json(key), "window": window_key, "samples": len(rs), "trustworthy_samples": len(good),
                    "current_estimate_bp": cur, "candidate_estimate_bp": cand,
                    "overruns_current": over_cur, "overruns_candidate": over_cand,
                    "max_trustworthy_charged_bp": max((r["charged_bp"] for r in good), default=None),
                    "capacity_change_bp": None if cur is None else cur - cand,
                    "verdict": "no_trustworthy_samples" if not good else ("safe" if over_cand == 0 else "would_overrun")})
    return {"candidate_revision": candidate.revision, "current_revision": current.revision if current else None,
            "window": window_key, "activated": False, "keys": out,
            "safe": bool(out) and all(k["verdict"] == "safe" for k in out)}

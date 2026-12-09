"""`scheduler estimates`: report overruns, replay candidate catalogs, mark concurrent use.
Public: add_parser, cmd_estimates. May import every package; no other package imports ops.
"""

from __future__ import annotations

import argparse
from typing import Callable

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import InstanceConfig
from ..estimates import active_catalog, estimates_report, mark_concurrent, parse_catalog, replay_catalog, sample_rows
from ..wiring import build_instance_registry
from .env import Env, add_common_flags, policy_for_read
from .output import EXIT_USAGE, CliError

def _window_key(cfg: InstanceConfig, policy=None) -> str:
    key = (policy or cfg.policy).weekly_window_key
    if key is None:
        raise CliError("no_weekly_window", "the policy has no weekly window, so no charge samples exist", EXIT_USAGE)
    return key


def cmd_estimates(env: Env) -> int:
    args, cfg = env.args, env.cfg
    sub = args.estimates_command
    if sub == "mark-concurrent":
        clock = env.readonly_clock()
        store, scope = env.init_store(clock)
        try:
            try:
                since = datetime.fromisoformat(args.since).astimezone(timezone.utc)
                until = datetime.fromisoformat(args.until).astimezone(timezone.utc)
            except ValueError:
                raise CliError("invalid_time", "--since and --until must be ISO-8601 instants with offsets", EXIT_USAGE)
            n = mark_concurrent(store, scope, since, until, args.reason, clock.now(), args.actor)
            return env.rep.result({"marked_samples": n, "since": since.isoformat(), "until": until.isoformat()})
        finally:
            store.close()
    store = env.open_store(readonly=True)
    try:
        policy, _ = policy_for_read(cfg, store)
        window = _window_key(cfg, policy)
        rows = sample_rows(store) if store is not None else []
        _, effective = build_instance_registry(cfg)
        current = (active_catalog(store) if store is not None else None) or effective
        if sub == "report":
            data = estimates_report(rows, current, window, min_raise_overruns=args.min_raise_overruns,
                                    min_reduction_samples=args.min_reduction_samples)
            data["note"] = "suggestions are advisory and never applied automatically; there are no unattended decreases"
            return env.rep.result(data)
        # replay
        try:
            candidate = parse_catalog(json.loads(Path(args.catalog).read_text(encoding="utf-8")))
        except OSError as exc:
            raise CliError("catalog_unreadable", f"cannot read {args.catalog!r}: {exc.strerror}", EXIT_USAGE)
        except json.JSONDecodeError as exc:
            raise CliError("catalog_invalid_json", f"catalog is not valid JSON: {exc.msg}", EXIT_USAGE)
        source = "recorded"
        if args.samples:
            rows = _load_synthetic(args.samples)
            source = "synthetic"
        data = replay_catalog(rows, current, candidate, window)
        data["samples_source"] = source
        return env.rep.result(data)
    finally:
        if store is not None:
            store.close()


def _load_synthetic(path: str) -> list[dict[str, Any]]:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CliError("samples_invalid", f"cannot load samples {path!r}: {type(exc).__name__}", EXIT_USAGE)
    items = raw.get("samples") if isinstance(raw, dict) else None
    if not isinstance(items, list) or not items:
        raise CliError("samples_invalid", "samples file must be an object with a non-empty samples list", EXIT_USAGE)
    out = []
    for i, s in enumerate(items):
        need = ("workload_kind", "workload_version", "slice_name", "quota_mapping", "execution_profile", "charged_bp")
        if not isinstance(s, dict) or any(k not in s for k in need):
            raise CliError("samples_invalid", f"samples[{i}] needs {list(need)}", EXIT_USAGE)
        out.append({"settlement_status": "settled", "concurrent_use": 0, "estimate_bp": s["charged_bp"], **s})
    return out


def add_parser(add: Callable[[str, str], argparse.ArgumentParser]) -> None:
    p = add("estimates", "estimate catalog: report overruns, replay candidates, mark concurrent use")
    es = p.add_subparsers(dest="estimates_command", required=True)
    for name, help_ in (("report", "overruns and suggested raises/reductions (advisory)"),
                        ("replay", "evaluate a candidate catalog without activating it"),
                        ("mark-concurrent", "mark samples that overlapped manual use as untrustworthy")):
        q = es.add_parser(name, help=help_)
        add_common_flags(q, top=False)
        if name == "report":
            q.add_argument("--min-raise-overruns", type=int, default=2)
            q.add_argument("--min-reduction-samples", type=int, default=10)
        elif name == "replay":
            q.add_argument("catalog", help="candidate catalog JSON")
            q.add_argument("--samples", metavar="FILE", help="synthetic samples instead of recorded outcomes")
        else:
            q.add_argument("--since", required=True)
            q.add_argument("--until", required=True)
            q.add_argument("--reason", required=True)
            q.add_argument("--actor", default="operator")


COMMANDS = {"estimates": cmd_estimates}

"""`scheduler probe {schema,read}`: the read-only Codex probe (Phase 0 evidence).

Read-only. There is deliberately no `turn` subcommand in this phase: turn probing
(which consumes allowance) arrives with Phase 3 and needs explicit authorization.

`--codex-command` is the Codex executable (for example `codex`); the probe
appends the App Server arguments itself. Nothing is guessed from PATH.
Evidence written to `--out` is sanitized: emails, account and workspace ids,
paths and tokens are never copied, and only allow-listed fields are kept.
Public: add_parser, cmd_probe. May import every package.
"""

from __future__ import annotations

import argparse
import json
import platform
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ... import __version__
from ...codex.appserver import AppServerClient, AppServerError, RpcError, RpcTimeout, TransportClosed
from ...codex.quota import USAGE_PRECISION_BP, classify_rpc_error, compute_fingerprint, sanitize_credits
from ...interfaces import Clock, SystemClock
from ...codex.runtime import APP_SERVER_ARGS, binary_version, generate_schema, schema_digest, split_command
from ...codex.sanitize import redact_text
from ..wiring import connect_app_server
from .env import Env, add_common_flags

# ------------------------------------------------------------ evidence shaping


def _epoch_iso(value: Any) -> str | None:
    if isinstance(value, int) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    return None


def _window_evidence(slot: str, window: Any, received_epoch: float) -> dict[str, Any] | None:
    if not isinstance(window, dict):
        return None
    resets = window.get("resetsAt")
    return {
        "slot": slot,
        "duration_mins": window.get("windowDurationMins"),
        "used_percent": window.get("usedPercent"),
        "resets_at_epoch": resets if isinstance(resets, int) else None,
        "resets_at_utc": _epoch_iso(resets),
        "seconds_until_reset": (resets - received_epoch) if isinstance(resets, int) else None,
    }


def _bucket_evidence(source: str, key: str | None, snapshot: Any, received_epoch: float) -> dict[str, Any]:
    snap = snapshot if isinstance(snapshot, dict) else {}
    plan = snap.get("planType")
    reached = snap.get("rateLimitReachedType")
    windows = [w for w in (_window_evidence(s, snap.get(s), received_epoch) for s in ("primary", "secondary")) if w]
    limit_id = snap.get("limitId") if isinstance(snap.get("limitId"), str) else key
    return {
        "source": source,
        "limit_id": redact_text(limit_id) if isinstance(limit_id, str) else None,
        "plan_type": plan if isinstance(plan, str) else None,
        "rate_limit_reached_type": reached if isinstance(reached, str) else None,
        "spend_control_reached": snap.get("spendControlReached") if isinstance(snap.get("spendControlReached"), bool) else None,
        "credits": sanitize_credits(snap.get("credits")),
        "windows": windows,
    }


def sanitize_rate_limits_response(response: Any, received_epoch: float) -> dict[str, Any]:
    """Allow-list projection of a GetAccountRateLimitsResponse for shared evidence."""
    if not isinstance(response, dict):
        return {"shape": "unexpected"}
    buckets: list[dict[str, Any]] = []
    by_id = response.get("rateLimitsByLimitId")
    if isinstance(by_id, dict):
        for key in sorted(by_id):
            buckets.append(_bucket_evidence("rateLimitsByLimitId", str(key), by_id[key], received_epoch))
    buckets.append(_bucket_evidence("rateLimits", None, response.get("rateLimits"), received_epoch))
    reset_credits = response.get("rateLimitResetCredits")
    count = reset_credits.get("availableCount") if isinstance(reset_credits, dict) else None
    ordinary = response.get("ordinaryUsageAllowed")
    return {
        "multi_bucket_map_present": isinstance(by_id, dict),
        "buckets": buckets,
        "ordinary_usage_allowed": ordinary if isinstance(ordinary, bool) else None,
        "account_id_present": response.get("accountId") is not None,
        "reset_credits_available_count": count if isinstance(count, int) and not isinstance(count, bool) else None,
        "usage_precision_bp": USAGE_PRECISION_BP,
        "usage_percent_type": "integer",
    }


def sanitize_account_response(response: Any) -> dict[str, Any]:
    if not isinstance(response, dict):
        return {"shape": "unexpected"}
    account = response.get("account")
    out: dict[str, Any] = {"requires_openai_auth": response.get("requiresOpenaiAuth") is True}
    if not isinstance(account, dict):
        out["account_type"] = None
        return out
    out["account_type"] = account.get("type") if isinstance(account.get("type"), str) else None
    plan = account.get("planType")
    out["plan_type"] = plan if isinstance(plan, str) else None
    email = account.get("email")
    if isinstance(email, str) and email.strip() and isinstance(plan, str):
        # Short prefix only: enough to notice drift between runs, not to look anyone up.
        out["identity_fingerprint_prefix"] = compute_fingerprint(email, plan)[:12]
    return out


def classify_error(exc: AppServerError, clock: Clock) -> dict[str, Any]:
    if isinstance(exc, RpcError):
        kind, retry_at = classify_rpc_error(exc, clock.now())
        return {"kind": kind.value, "rpc_code": exc.code, "detail": redact_text(exc.message),
                "retry_at": retry_at.isoformat() if retry_at else None}
    if isinstance(exc, RpcTimeout):
        return {"kind": "transport", "detail": "timeout"}
    if isinstance(exc, TransportClosed):
        return {"kind": "transport", "detail": "connection closed"}
    return {"kind": "transport", "detail": type(exc).__name__}


# ------------------------------------------------------------------ operations


def run_read_probe(
    client: AppServerClient,
    *,
    count: int,
    interval: float,
    clock: Clock | None = None,
    sleep: Callable[[float], None] = time.sleep,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Handshake already done. Reads account once, then rate limits `count` times."""
    clock = clock or SystemClock()
    evidence: dict[str, Any] = {"synthetic": False, "reads": []}
    try:
        evidence["account"] = sanitize_account_response(
            client.request("account/read", {"refreshToken": False}, timeout))
    except AppServerError as exc:
        evidence["account_error"] = classify_error(exc, clock)
    for index in range(count):
        if index:
            sleep(interval)
        requested_at, requested_mono = clock.now(), clock.monotonic()
        entry: dict[str, Any] = {"index": index, "requested_at": requested_at.isoformat()}
        try:
            response = client.request("account/rateLimits/read", None, timeout)
        except AppServerError as exc:
            received_at, received_mono = clock.now(), clock.monotonic()
            entry["error"] = classify_error(exc, clock)
        else:
            received_at, received_mono = clock.now(), clock.monotonic()
            entry["result"] = sanitize_rate_limits_response(response, received_at.timestamp())
        entry["received_at"] = received_at.isoformat()
        entry["latency_seconds"] = round(received_mono - requested_mono, 6)
        evidence["reads"].append(entry)
    return evidence


def cmd_schema(env: Env) -> int:
    args, out_stream = env.args, env.rep.out
    command = _command(env)
    out = Path(args.out)
    print(f"probe schema: will run `{split_command(command)[0]} --version` and `{split_command(command)[0]} "
          f"app-server generate-json-schema` into a temporary directory, then write version, platform and schema "
          f"digest to {out}/schema.json. No account access.", file=out_stream)
    version = binary_version(command)
    with tempfile.TemporaryDirectory(prefix="codex-schema-") as tmp:
        result = generate_schema(command, tmp)
        if result.returncode != 0:
            print("schema generation failed", file=sys.stderr)
            return 1
        digest, files = schema_digest(tmp)
    out.mkdir(parents=True, exist_ok=True)
    record = {
        "codex_version": version,
        "platform": platform.platform(),
        "python": platform.python_version(),
        "probe_version": __version__,
        "schema_sha256": digest,
        "schema_file_count": files,
    }
    (out / "schema.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(record, indent=2), file=out_stream)
    return 0


def cmd_read(env: Env) -> int:
    args, out_stream = env.args, env.rep.out
    command = _command(env)
    out = Path(args.out)
    print(f"probe read: will start `{' '.join([split_command(command)[0], *APP_SERVER_ARGS])}` over stdio, run "
          f"initialize, account/read, then {args.count} account/rateLimits/read call(s) {args.interval}s apart. "
          f"It starts no turn and uses no model allowance. Sanitized evidence goes to {out}/read-evidence.json.",
          file=out_stream)
    try:
        client = connect_app_server(command, "allowance-scheduler-probe", env.kw.get("transport_factory"))
        try:
            evidence = run_read_probe(client, count=args.count, interval=args.interval, clock=env.kw.get("clock"),
                                      sleep=env.kw.get("sleep", time.sleep))
        finally:
            client.close()
    except AppServerError as exc:
        evidence = {"synthetic": False, "fatal": classify_error(exc, SystemClock()), "reads": []}
    out.mkdir(parents=True, exist_ok=True)
    (out / "read-evidence.json").write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out}/read-evidence.json", file=out_stream)
    return 0 if "fatal" not in evidence else 1


def _command(env: Env) -> str:
    """The Codex executable: `--codex-command`, else `codex.command` of the instance config. No PATH guessing."""
    return env.args.codex_command or env.cfg.codex_command  # type: ignore[union-attr]


def needs_config(args: argparse.Namespace) -> bool:
    return not args.codex_command


def add_parser(add: Callable[[str, str], argparse.ArgumentParser]) -> None:
    p = add("probe", "read-only Codex probe: schema digest, version, account and rate-limit reads (no turn)")
    sub = p.add_subparsers(dest="probe_command", required=True)
    for name, help_text in (("schema", "record version, platform and schema digest"),
                            ("read", "initialize, account/read and N rate-limit reads")):
        q = sub.add_parser(name, help=help_text)
        add_common_flags(q, top=False)
        q.add_argument("--codex-command", default=None,
                       help="Codex executable, e.g. 'codex' (default: codex.command of the instance config)")
        q.add_argument("--out", required=True, help="output directory for sanitized evidence")
        if name == "read":
            q.add_argument("--count", type=int, default=3)
            q.add_argument("--interval", type=float, default=30.0, help="seconds between reads")


def cmd_probe(env: Env) -> int:
    args = env.args
    if getattr(args, "count", 1) < 1:
        print("--count must be at least 1", file=sys.stderr)
        return 2
    if not _command(env):
        print("--codex-command is required (or codex.command in the configuration)", file=sys.stderr)
        return 2
    return {"schema": cmd_schema, "read": cmd_read}[args.probe_command](env)


COMMANDS = {"probe": cmd_probe}

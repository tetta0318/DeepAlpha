"""Phase 0 probe CLI: `python -m allowance_scheduler.probe {schema,read}`.

Read-only. There is deliberately no `turn` subcommand in this phase: turn probing
(which consumes allowance) arrives with Phase 3 and needs explicit authorization.

`--codex-command` is the Codex executable (for example `codex`); the probe
appends the App Server arguments itself. Nothing is guessed from PATH.
Evidence written to `--out` is sanitized: emails, account and workspace ids,
paths and tokens are never copied, and only allow-listed fields are kept.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from . import __version__
from .appserver import AppServerClient, AppServerError, RpcError, RpcTimeout, SubprocessTransport, TransportClosed
from .codex_quota import USAGE_PRECISION_BP, classify_rpc_error, compute_fingerprint, sanitize_credits
from .interfaces import Clock, SystemClock
from .sanitize import redact_text

APP_SERVER_ARGS = ["app-server", "--listen", "stdio://"]


def schema_digest(directory: str | Path) -> tuple[str, int]:
    """Deterministic digest over relative paths and file bytes. Returns (hex, file count)."""
    root = Path(directory)
    files = sorted(p for p in root.rglob("*") if p.is_file())
    outer = hashlib.sha256()
    for path in files:
        rel = path.relative_to(root).as_posix()
        outer.update(rel.encode("utf-8") + b"\0" + hashlib.sha256(path.read_bytes()).hexdigest().encode() + b"\n")
    return outer.hexdigest(), len(files)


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


def _run(cmd: Sequence[str], timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout, check=False)


def cmd_schema(args: argparse.Namespace) -> int:
    command = shlex.split(args.codex_command)
    out = Path(args.out)
    print(f"probe schema: will run `{command[0]} --version` and `{command[0]} app-server generate-json-schema` "
          f"into a temporary directory, then write version, platform and schema digest to {out}/schema.json. "
          "No account access.")
    version = _run([*command, "--version"]).stdout.strip()
    with tempfile.TemporaryDirectory(prefix="codex-schema-") as tmp:
        result = _run([*command, "app-server", "generate-json-schema", "--out", tmp], timeout=180)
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
    print(json.dumps(record, indent=2))
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    command = shlex.split(args.codex_command)
    out = Path(args.out)
    server = [*command, *APP_SERVER_ARGS]
    print(f"probe read: will start `{' '.join([command[0], *APP_SERVER_ARGS])}` over stdio, run initialize, "
          f"account/read, then {args.count} account/rateLimits/read call(s) {args.interval}s apart. "
          f"It starts no turn and uses no model allowance. Sanitized evidence goes to {out}/read-evidence.json.")
    transport = SubprocessTransport(server)
    client = AppServerClient(transport)
    try:
        client.initialize("allowance-scheduler-probe", __version__)
        evidence = run_read_probe(client, count=args.count, interval=args.interval)
    except AppServerError as exc:
        evidence = {"synthetic": False, "fatal": classify_error(exc, SystemClock()), "reads": []}
    finally:
        client.close()
    out.mkdir(parents=True, exist_ok=True)
    (out / "read-evidence.json").write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out}/read-evidence.json")
    return 0 if "fatal" not in evidence else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m allowance_scheduler.probe", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, fn, help_text in (("schema", cmd_schema, "record version, platform and schema digest"),
                                ("read", cmd_read, "initialize, account/read and N rate-limit reads")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--codex-command", required=True, help="Codex executable, e.g. 'codex' (no default)")
        p.add_argument("--out", required=True, help="output directory for sanitized evidence")
        p.set_defaults(func=fn)
        if name == "read":
            p.add_argument("--count", type=int, default=3)
            p.add_argument("--interval", type=float, default=30.0, help="seconds between reads")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "count", 1) < 1:
        print("--count must be at least 1", file=sys.stderr)
        return 2
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

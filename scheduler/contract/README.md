# Codex usage contract: evidence record

Status: Phase 0 code and fixtures are in place. A live read-only probe (P0.1) passed on 2026-12-09 and pinned the binary, schema digest and quota mapping. Included-only eligibility and a supervised turn are not verified, so live dispatch stays disabled (P0.4). Only an operator who has real sanitized evidence below may change a flag in `status.json`.

## Version matrix

| Item | Value | State |
| --- | --- | --- |
| Codex binary | `codex-cli 0.163.0` | pinned in `status.json` |
| App Server schema digest (sha256) | `89fe2000fd0efb67f607e6c5f619eea15e510fcace39ae247947b8343d3fff09` (318 files, digest method in `probe.schema_digest`) | computed from `codex app-server generate-json-schema`, pinned |
| Platform | macOS arm64 | |
| Mapping revision | `codex-0.163.0-r1`: limit id `codex` from `rateLimitsByLimitId`; `short` = 300 min, `weekly` = 10080 min | live-verified (read only) |
| Usage precision | integer percent (`usedPercent` is int32), i.e. 100 bp | schema-derived |
| Transport | stdio, newline-delimited JSON without a `jsonrpc` member; `initialize` then `initialized` | live-confirmed |

Methods used: `initialize`, `initialized`, `account/read`, `account/rateLimits/read`. No turn methods are used in this phase.

## Scenario table (probe steps 1-5)

| # | Scenario | Step | Status | Evidence |
| --- | --- | --- | --- | --- |
| 1a | Record version, platform, schema digest | 1 | pending-live (code done; `probe schema`) | `schema.json` |
| 1b | stdio handshake and ChatGPT auth via `account/read` | 1 | live-passed: account type `chatgpt`, plan `plus` | `read-evidence.json` (not committed) |
| 1c | Pin account, workspace identity, auth mode, model, effort, service tier | 1 | pending-live (fingerprint logic fixture-tested; workspace id availability unknown) | |
| 1d | Revalidate on account or configuration change | 1 | fixture-only (`IDENTITY_CHANGED`) | `account_changed_*` |
| 2a | Repeated reads with no task: receipts, bucket ids, durations, resets, precision, credits, errors | 2 | live-passed (3 reads, 5 s apart) | see "Live read 2026-12-09" |
| 2b | Compare with official usage view | 2 | pending-live (manual) | |
| 2c | Mapping per execution profile, controlling windows | 2 | pending-live | |
| 2d | Absent fields never mean unused | 2 | fixture-only (`MISSING_WINDOW`) | `rate_limits_missing_weekly` |
| 2e | Slot swap, compat-only, map without bucket, duplicates, invalid values | 2 | fixture-only | `rate_limits_*` |
| 3a | Included-only setup confirmed | 3 | pending-live | |
| 3b | One supervised read-only turn: before snapshot, event ordering, terminal status, post-turn reads | 3 | pending-live (turn probe arrives with Phase 3) | |
| 3c | Timeout and interrupt behavior | 3 | fixture-only until supervised | |
| 4a | Natural reset and idle-window representations | 4 | pending-live (`idle_rule_verified` stays false) | `rate_limits_expired_reset` |
| 4b | 429 and rate-limit errors | 4 | fixture-only | reader tests |
| 4c | Missing data | 4 | fixture-only | |
| 4d | Identity drift | 4 | fixture-only | |
| 4e | Duplicate events | 4 | fixture-only (Phase 3) | |
| 4f | Delayed accounting | 4 | fixture-only (Phase 3) | |
| 4g | Ambiguous dispatch | 4 | fixture-only (Phase 3) | |
| 5a | Can the environment prevent spending credits or overage; manual-use headroom changes | 5 | pending-live | |
| 5b | Included-only gating, including auto-reload, credit balance, overage, banked resets | 5 | pending-live; live runner stays closed until verified | |
| 5c | `ordinaryUsageAllowed` null/false handling | 5 | fixture-only (null is recorded, never treated as allowed) | `rate_limits_ordinary_*` |

## Live read 2026-12-09

Three `account/rateLimits/read` calls with no task running, on macOS arm64 with `codex-cli 0.163.0`:

- `rateLimitsByLimitId` was present with one bucket, `codex`. The compat `rateLimits` view mirrored the same bucket.
- `primary` = 300-minute window, `secondary` = 10080-minute window. Values stayed constant across reads. Usage is integer percent.
- `ordinaryUsageAllowed` = true, `rateLimitReachedType` = null, `spendControlReached` = false.
- Credits: `hasCredits` false, `unlimited` false, and a balance field was present. The account reported 2 available rate-limit reset credits. The adapter never redeems them.
- Response latency: 3.6 s on the first read after startup, then 1.2 s and 0.7 s. The 15 s freshness budget holds, but the first read after spawning App Server uses a quarter of it.

These reads establish the mapping only. They do not establish charging behavior, included-only eligibility (step 5), or idle-window representation (step 4).

## Running the probe

Run from `scheduler/` with the package importable (`PYTHONPATH=src` or an editable install). The probe is read-only and has no `turn` subcommand; turn probing arrives with Phase 3.

```sh
python -m allowance_scheduler.probe schema --codex-command codex --out <evidence-dir>
python -m allowance_scheduler.probe read   --codex-command codex --out <evidence-dir> --count 5 --interval 60
```

`--codex-command` and `--out` are required and nothing is guessed from the environment. `read` starts `codex app-server --listen stdio://`, calls `account/read` once and `account/rateLimits/read` N times, and prints this plan before starting. Evidence keeps only allow-listed fields (receipt timings, bucket ids, durations, resets, precision, credit booleans, ordinary-usage flag, reached type, classified errors, a 12-character identity fingerprint prefix). Emails, account and workspace ids, paths, balances and tokens are not written. Review the files before sharing them.

## Fixtures

`tests/fixtures/codex/*.json` are synthetic and marked `"_synthetic": true`. They follow the 0.163.0 schema shapes and contain no real account data. Replace or supplement them with sanitized live captures after the live checks, then bump the mapping revision.

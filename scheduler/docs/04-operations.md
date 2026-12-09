# Phase 4. Deployment, utilization, and portability

## CLI and runtime

Install the package from its directory. Use explicit config, state, and artifact paths. The initial target is a single POSIX host and a local filesystem that supports the database and process lock semantics. An instance operates on one allowance scope, and projects sharing that scope submit to that instance. Run the worker in the foreground under an operator-selected process supervisor after acceptance. The supervisor may restart the process. It does not bypass recovery or pause state.

| Command | Behavior |
| --- | --- |
| `scheduler enqueue <task.json>` | Validate, insert idempotently, and wake the worker |
| `scheduler status` | Read persisted task/attempt states, reasons and next check, source age, dated charge, cap, reserves and outstanding settlement |
| `scheduler run --dry-run` | Evaluate using fixtures or explicitly selected read-only quota reads. No live turn, reservation, charge or task-state mutation |
| `scheduler run --once` | Dispatch at most one eligible attempt and settle or record unresolved state before exit |
| `scheduler run` | Continue dispatching and reassessing until stopped |
| `scheduler pause` / `resume` | Persist the requested admission control and wake the worker. Pause permits active settlement. Resume still requires account and quota checks |
| `scheduler cancel <task-id>` | Terminalize waiting work or persist an interruption request for an active turn. Final state follows verified outcome and settlement |
| `scheduler reconcile <attempt-id>` | Record operator evidence and resolve the named outstanding attempt as specified in Phase 2 |

Provide consistent machine-readable output for decisions and machine-stable reason codes. Distinguish empty queue, dependencies or retry time, paused, disallowed day, insufficient quota by window, invalid readings, unverified included-only setup, and unresolved attempt. Store policy revision with admission and status data. A policy change is validated and persisted before it applies. Changing scope identity, window mapping, or policy timezone requires an idle migration with a documented ledger cutover, or a new independently verified instance. Requests to claim must reject obsolete policy revisions. On process shutdown stop new admissions, request interruption if a turn is active, and persist what is known before exit. Restart must remain correct even if the worker is killed first.

## Measuring and improving use of available allowance

Measure completed tasks, validated checkpoints, failures, time with runnable work and a fitting observed budget, skipped candidates and blocking reasons, reserve crossings, unresolved settlements, and observed allowance left before reset. Track provider or ledger accuracy limitations separately so time blocked by stale readings is visible. Select tasks by the Phase 1 policy, and use smaller registered slices to reduce capacity stranded behind a large estimate. Report when the queue contains runnable tasks but every slice is too large for the observed headroom.

Begin with a fixed estimate catalog keyed by workload version, slice class, quota mapping and execution profile. Save anonymized outcome aggregates and estimate overruns per key. Change estimates through a versioned catalog revision. Raise estimates when repeated overruns indicate underestimation. Evaluate suggested reductions only using enough trustworthy samples for the exact key, excluding unknown settlement, epoch changes, and known concurrent use. Replay candidate estimates on recorded or synthetic scenarios before activating them. No unattended estimate decreases in v1. Monitor acceptance should prioritize actual useful progress and time lost to dispatch or settlement as well as reserve adherence.

## End-to-end acceptance

- **P4.1** With a fake clock and fake provider, drive short-window exhaustion, replenishment, weekly exhaustion and replenishment, daily and calendar constraints, and mid-turn invalid observation. Verify useful work resumes at the first eligible reevaluation and state survives restart.
- **P4.2** Replay a queue with an oversized high-priority task, feasible smaller work, and an aged task that becomes feasible after reset. Assert selection order and no idle interval after settlement while fresh evidence and a fitting slice are available.
- **P4.3** Copy only `scheduler/` to a clean directory outside DeepAlpha. Install and run the fake-worker tests and one CLI smoke test from another working directory. Submit two unrelated workloads sharing one simulated allowance and prove they use one budget and produce independent artifacts.
- **P4.4** In the verified live setup, run a supervised acceptance task and verify result, ledger, restart behavior, and reason for the subsequent decision. Enable unattended mode only after the live contract and billing prerequisites pass. Review early runs for estimate overruns, unused headroom and settlement failures before broadening the run calendar.

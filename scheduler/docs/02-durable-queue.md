# Phase 2. Durable queue, execution journal, and recovery

Use a local SQLite database with transactional schema migrations, foreign keys, WAL and full synchronous durability. The worker holds an OS-backed exclusive lock for the database's canonical path for its process lifetime. CLI writers use short transactions. State transitions use expected-state checks inside `BEGIN IMMEDIATE`. A partial unique constraint enforces at most one outstanding attempt per scope. Keep runtime data outside task-writable roots.

## Persistent records

| Record | Required fields and invariants |
| --- | --- |
| Scope | Stable local ID, pinned account/workspace and mapping fingerprints, active policy revision, pause flag, verification state, provider retry deadline by call class |
| Task | ID, project ID, project-scoped idempotency key, workload kind and schema version, validated JSON payload, bounded slice definitions, priority, creation and runnable times, optional deadline, retry policy, state, latest checkpoint reference and revision |
| Dependency | Task ID and prerequisite ID. References exist at enqueue time. Insert task and dependencies atomically, reject self-dependencies and cycles. A completed prerequisite means its task result passed the workload adapter's validation |
| Attempt | Unique ID, task ID, ordinal, project and slice revisions, worker correlation data, phase, claim day/time, dispatch deadline, observer snapshot IDs, bounded turn deadline, result and settlement state, and sanitized diagnostics |
| Ledger entry | Attempt ID, scope, claim day, reserved estimate, charged amount, status and evidence. A unique attempt ID prevents duplicate settlement. Sum reserved amounts for unsettled attempts and charged amounts for settled attempts |
| Observation and decision | Scope and mapping, request timing, normalized windows or failure, chosen action, reasons and wake-up time. Keep admission and settlement evidence referenced by attempts |
| Operator event | Scope, time, actor, expected attempt or policy revision, operation, reason and evidence reference |

Retrying enqueue with the same project ID and idempotency key returns the saved task if the immutable request is identical. Otherwise return a conflict. Task states are `queued`, `active`, `blocked`, `succeeded`, `failed`, `cancelled`, and `expired`. Only `succeeded` satisfies a dependency. A terminal unsuccessful prerequisite blocks its dependents with its ID and outcome. Expiry prevents new starts. An active attempt may continue only until the earlier of the task deadline and its per-turn deadline. Tasks may have a maximum total started-turn count and must have a finite failure retry limit. Keep immutable attempt history and a reason for every task transition.

## Transaction and execution boundary

| Step | Durable transition |
| --- | --- |
| Claim | Verify the task, checkpoint revision, calendar and controls. Set task active, insert a `prepared` attempt with the admission snapshot, and reserve its weekly estimate in one transaction |
| Prepare context | Produce the workspace and executor handle. Store the handle and inspectable provider thread reference before launch. A crash during preparation may leave an unreferenced local workspace or empty thread. Adoption or cleanup must be deterministic by attempt ID |
| Build dispatch intent | Check prerequisites again and commit `dispatching`, with the refreshed baseline if needed, the already-known thread, and a local request correlation ID, before any write that can start model work |
| Acknowledge start | Record the provider turn ID and move to `running` on the correlated start response or authoritative start evidence. A definitely rejected or definitely unsent launch releases the reservation and records its outcome |
| Save outcome | Validate the result, preserve checkpoint/artifact references, and save the provider terminal state. Move to `settling` even for failed or interrupted turns that may have consumed allowance |
| Resolve | Finalize the ledger charge, attempt and task transition in the same transaction. Valid completion succeeds the task. A valid checkpoint can yield back to the queue. A definite retryable failure retries with backoff if scope and workload rules allow it. An ambiguous outcome stays outstanding with a recovery reason |

A successful checkpoint must advance the workload's progress marker and pass its validation. A checkpoint followed by another turn does not consume a failure retry, but does consume a started-turn slot when an overall limit is configured. Invalid output or no progress yields a typed failure and uses the failure retry policy. Count definite transient pre-launch failures separately and bound their retries as well. Start with at most two retries per failure class with backoff, and require explicit workload classification of which operations are safe to repeat. Persist an attempt result before discarding its working context. Durable references must resolve after restart.

A pause or cancellation committed before the dispatch intent prevents the launch. After that boundary, pause permits the attempt to finish, and cancellation requests interruption. If completion and cancellation race, verified completion with an accepted result succeeds the task. A verified cancelled turn produces `cancelled` after settlement. A workload reporting `blocked` moves its task to `blocked` after settlement and records the required external action. Expiry or exhaustion of a retry or started-turn limit terminalizes the task with the specific reason and leaves its last checkpoint available for inspection.

## Meter settlement

1. Use the pre-dispatch baseline and post-turn normalized observations for the weekly ledger. Other windows may provide calibration evidence when comparable. Compare only same-scope, same-window observations. A window identity is the live-verified identity, normally the mapped bucket, duration and reset timestamp. The live contract showed the reported reset drifting by about one second between reads, so reset timestamps within 120 s identify the same epoch. Repair or restart must never silently join different epochs. An unobservable short-window delta alone does not invalidate an otherwise valid weekly charge.
2. Poll post-turn reads within the configured settlement deadline, starting with a 60-second deadline as a proposed default. Select a charge only under the probe-verified freshness and reflection rules. For a trustworthy same-epoch pair, subtract the exact reported weekly decimals first and then round the positive delta up to bp. Use the same arithmetic for active monitoring. A zero or regressed reading after a possibly dispatched turn is ambiguous unless the live contract supplies affirmative evidence of settlement. Decision (2026-12-10, from the supervised run): the provider reports integer percent, so a small turn can leave the weekly reading unchanged. If the weekly delta is zero and another mapped window rose within the same epoch, the meter has reflected the turn, and the attempt is charged one reporting step (100 bp) as the upper bound of the hidden weekly delta. If no window moved, the attempt stays ambiguous. If there is no weekly window and no daily cap, record the charge as unavailable, with the available observations. Require a verified fresh provider reading before further admission in that configuration.
3. Whole-account deltas can include simultaneous manual usage and may be higher than task usage. Never subtract guessed manual usage. Mark these observations as unsuitable for automatic estimate reductions. Charge the start day even if settlement finishes the next day. A weekly reset between readings, changed scope, stale or missing reads, or unresolved reflection delay leaves the attempt unsettled. Retain the existing estimate reservation and block new starts for that scope until reconciled.
4. Provide an auditable reconciliation action for a named attempt. Require terminal outcome evidence, a documented charged amount or proof of zero, and a reason. If consumption remains unknowable, allow an explicit conservative charge that covers the unresolved usage envelope and prevents further dispatch against any affected bounded day. Record both estimate and applied charge. Operator actions cannot clear the requirement for a fresh and valid admission read.

## Recovery

At startup acquire the singleton lock, read outstanding attempts, and reconcile them before considering new work. A `prepared` attempt cannot have sent a model turn and can release its reservation. A `dispatching` or `running` attempt must be inspected using its saved thread, recorded turn ID when available, and the provider history. A terminal turn resumes capture and settlement. A confirmed live turn is observed or interrupted through a verified reattachment path. Unknown thread or transport failure alone is insufficient evidence of non-dispatch or completion. Preserve the workspace and require reconciliation if the live probe cannot establish the prior outcome.

There is no distributed transaction between SQLite and the provider. An ambiguous send is never automatically replayed. Retry is allowed after definite non-dispatch, or after known termination and settlement when the workload confirms re-execution is safe using the checkpoint and artifact state. Project integrations must isolate modifications by task and use idempotent or explicitly approved handling for external effects.

## Acceptance

- **P2.1** Duplicate enqueue, dependency failure, expired work, bounded retries, and checkpoint continuation produce deterministic task states.
- **P2.2** Kill the worker before claim commit, after commit, before launch, after an accepted launch but before acknowledgement, and after result save. No unresolved turn is launched again. Terminal recovery settles exactly one ledger entry per attempt.
- **P2.3** Same-epoch, delayed, ambiguous-zero, reset-crossing and midnight scenarios preserve the charge or block reason on restart. No missing reading is treated as zero.
- **P2.4** Two workers targeting the same store cannot dispatch simultaneously. Race pause or cancellation against claim and dispatch, then verify status and reservation consistency.

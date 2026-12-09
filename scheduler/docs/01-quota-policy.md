# Phase 1. Quota admission and wake-up

Implement the policy as a pure decision function over a queue snapshot, durable state, a normalized observation, and time. The host first checks whether any task could run. It reads provider usage only when needed for admission, in-flight monitoring, or settlement.

## Configuration

| Setting | DeepAlpha example | All-days example |
| --- | --- | --- |
| Policy timezone | `Asia/Tokyo` | Explicit IANA timezone |
| Allowed start days | Thu–Sun | All seven days |
| Short reserve | 1000 bp | Explicit operator value |
| Weekly reserve | 2000 bp | Explicit operator value |
| Daily maximum | 2000 bp of the weekly allowance | `null` for no local daily cap |
| Snapshot max age | 15 s | 15 s |
| Idle poll when no local event is available | 5 s | 5 s |
| Active monitor interval | 15 s | 15 s |
| Recheck while waiting for capacity | At most 300 s | At most 300 s |

Times are proposed defaults. The live probe can require different values. Validate finite positive intervals, non-empty explicit allowed days, reserves in `[0,10000]`, and a positive cap at most `10000` when configured. Require explicit window mappings and reserves for every governing window. A daily cap requires a mapped weekly window. A slice estimate for each governing window is a positive integer. The estimate already includes the model/profile-specific margin. Day eligibility is checked at launch. A turn may finish after midnight. There is no daily rollover of unused allocation.

## Admission

1. Refuse new dispatch when stopped, paused, an attempt is outstanding, scope verification failed, or the provider's durable retry deadline is in the future. Determine the local day from the claim instant, and reject launches outside configured start days. Require a queued task with all dependencies satisfied, its retry time reached, and time remaining until expiry.
2. Use one complete, coherent quota read for the decision. Require the pinned scope and mapping, valid finite values in range, no generic blocking quota error, and both request and response within the freshness budget at commit and before the RPC write. Use monotonic elapsed time in-process. Treat usage as conservatively rounded up to bp. An observation whose reset is due must be refreshed or classified by a probe-verified idle rule. An idle representation may support admission only if the live contract establishes the available headroom. Preserve it as a distinct state without a fabricated epoch.
3. Compute headroom for each window as `10000 - used_bp - reserve_bp`. With a daily cap, also compute `cap - charged_bp - reserved_bp` on the claim day. Choose a task only when all slice estimates fit. Equal headroom qualifies. A previously recorded charge may exceed a cap due to real usage. This blocks new admissions that day. External use is reflected in provider headroom, and outstanding ledger reservations are never ignored.
4. Rank runnable tasks by effective priority descending, waiting timestamp ascending, task ID ascending. Effective priority is base priority in `[0,99]` plus one point per full hour since the task last became runnable. Freeze aging while ineligible and reset waiting time after dispatch. Scan in order until a slice fits. Each task defines a non-empty list of slices in preferred execution order, with a distinct bounded-work contract for each slice. Try the first fitting slice for that task. Never invent a smaller slice by lowering its estimate. If no slice fits, retain tasks and report the blocking dimensions. If a static local rule prevents every slice from ever fitting, surface that condition in status and re-evaluate on policy or task revision.
5. Atomically claim and reserve after rechecking mutable prerequisites. Once preparation completes, refresh a stale observation and revalidate the claimed slice against the new reading, excluding that attempt's own reservation from the daily comparison. Persist the validated pre-dispatch snapshot as the settlement baseline. Recheck freshness, calendar day, policy revision, and task state immediately before dispatch. Release a definitely unsent attempt and reevaluate if any required condition fails. Once settled, reevaluate the queue immediately, so spare allowance can be used by the next fitting turn.

Example: short used 8800 bp with a 1000 bp reserve gives 200 bp of short headroom. Weekly used 6500 bp with a 2000 bp reserve gives 1500 bp. The daily cap is 2000 bp and 700 bp is charged, giving 1300 bp. A slice estimated at short 250 and weekly 400 waits. A lower-ranked slice estimated at short 200 and weekly 400 starts.

## Active policy and waiting

An accepted turn can use more than its estimate. During execution, check the deadline and stop request continuously using the worker loop and refresh limits periodically as configured. A fresh observation that reaches a reserve, quota exhaustion, or the daily cap (prior charges plus current attributable weekly delta) requests interruption. Snapshot errors or unknown epoch, while a turn is active, trigger a fresh read bounded by the freshness budget since the last valid observation. If no valid observation arrives by that deadline, request interruption. At a verified natural reset, request interruption if the new epoch prevents attribution. A completed turn always goes through settlement. Shared usage, reporting lag, and interruption latency limit the precision of these controls.

Return a typed decision with the policy revision, observation ID if read, chosen task and slice if applicable, blocking reasons, and next check time. Select the earliest relevant event that may change the decision: a reported reset, the next allowed local day, a task becoming due, an expiry, or a queue/control change. Compute civil date boundaries in the configured timezone, including timezone transitions. For exhausted capacity, also poll at the configured interval to catch earlier changes. Use bounded exponential backoff with jitter for transient read failures, starting at 5 seconds and capped at 300. A server-provided retry deadline is a lower bound on further provider calls of the affected class. Persist retry deadlines and reason codes across restart. If a reset instant has passed and the response has not changed, apply backoff. Never hot-loop or start from a projected reset.

## Acceptance

- **P1.1** A fake clock proves weekday, local midnight, timezone transition, exact cap and reserve, and one-bp-over boundaries.
- **P1.2** Short-only, weekly-only, and daily-only blockers are distinguishable. A fitting lower-ranked task or registered smaller slice starts. An aged task gains precedence when eligible and feasible.
- **P1.3** Stale, missing, mismapped, or expired snapshots produce no dispatch. A fresh recovery observation resumes eligible work without waiting unnecessarily.
- **P1.4** A queue insertion, day change, pause, retry deadline, and provider reset cause reevaluation with no busy loop or duplicate admission.
- **P1.5** A monitored limit crossing, cap crossing, prolonged observation loss, or deadline requests interruption once and keeps the attempt outstanding until its outcome and charge are resolved.

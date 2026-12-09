# Scheduler design

Status: proposed implementation design. The authenticated runtime probe and the policy choices listed below are pending.

The scheduler turns available, included Codex allowance into progress on queued tasks. A deployment can share one queue across projects using the same allowance. The scheduler decides when and what to run, dispatches one bounded turn at a time, preserves progress, and explains why it is waiting. Project-specific inputs, artifacts, validation, and release operations belong to the project integration.

## Boundaries

| Component | Owns |
| --- | --- |
| Core | Task and attempt lifecycle, dependencies, ordering, calendar and quota policy, recovery, and decisions |
| SQLite store | Queue, attempts, billing-day ledger, operator controls, and durable decision history |
| Codex adapter | Authentication checks, normalization of provider limits, and turn lifecycle over the public App Server interface |
| Workload adapter | Authorized workspace, input construction, result validation, and checkpoint or artifact references |
| CLI host | Instance configuration, the worker loop, operator commands, filesystem paths, and wake-ups |

Proposed v1 runtime: a standalone Python package and CLI, SQLite on a local filesystem, and one active turn per allowance scope. Keep package metadata, source, and tests inside this directory when implementing. Source code inside the package must run with the working directory outside DeepAlpha, with explicit configuration and data paths. One allowance scope belongs to one worker and one database across all projects that share it. Separately deployed schedulers using the same pool cannot coordinate and are outside the v1 operating contract.

A task can request any authorized workload that fits the execution environment. A long task can make progress across multiple turns using durable checkpoints. DeepAlpha is the first consumer. Its Git and review workflow stays in the DeepAlpha integration.

## Implementation order

| Phase | Specification | Depends on | Exit condition |
| --- | --- | --- | --- |
| 0 | [Codex contract probe](docs/00-codex-contract.md) | Target Codex binary and authorized account for live checks | Sanitized evidence identifies the billed pool, runtime behavior, and conditions for included-only execution |
| 1 | [Quota admission and wake-up](docs/01-quota-policy.md) | Normalized interface below | Fake-clock tests prove admission, candidate selection, wait reasons, and quota recovery |
| 2 | [Queue, execution journal, and recovery](docs/02-durable-queue.md) | Phase 1 policy | A fake worker proves durable dispatch, checkpoints, settlement, and crash recovery |
| 3 | [Codex and workload adapters](docs/03-execution.md) | Phases 0–2 | The fake transcript suite passes and a supervised real task is reconciled |
| 4 | [Deployment, utilization, and portability](docs/04-operations.md) | Phases 1–3 | Two unrelated projects run through one allowance scope, and an isolated copy works outside DeepAlpha |

Phases 0 and 1 can start independently. Phases 1 and 2 use fixtures while live findings are pending. If the live contract differs from a fixture assumption, update the adapter mapping and rerun downstream acceptance tests before enabling real execution.

## Cross-component interfaces

| Interface | Contract |
| --- | --- |
| Clock | UTC instant for persisted times and calendar conversion. Monotonic time for relative deadlines while a process is alive |
| Quota reader | A fresh observation for a pinned `scope_id` and `mapping_revision`, or a typed failure. The observation has request start, receipt time, and all required windows with named keys, exact reported decimal usage for settlement, usage rounded up to basis points for admission, reset time, and epoch identity when available |
| Executor | Prepare without model usage, dispatch one turn, inspect correlated state, and request interruption. A successful prepare gives a durable handle. Unknown dispatch outcomes must be distinguishable from definite rejection |
| Workload | Validate input, prepare context, and validate the terminal result. Returns a checkpoint, artifacts, or a typed failure. References are scoped to the task and attempt |
| Store | Atomic state transitions, reservations, and ledger entries. The host owns the singleton process lock |

Use `1 bp = 0.01 percentage point`, and `10000 bp = 100%`. Use UTC for stored instants and an IANA timezone for local policy days. All interfaces must be usable with fixtures that require neither network access nor a real account.

## Design decisions for review

- Keep the existing DeepAlpha profile as the initial example. Supply an opt-in all-days profile with no scheduler daily cap, explicit reserves, and an included-only allowance gate. The quota policy describes both profiles.
- Use bounded Codex turns rather than an opaque job that can run until the allowance is exhausted. Run the highest-ranked eligible turn that fits, and use smaller queued work or an explicitly registered smaller slice when the highest-ranked task cannot fit.
- Start with SQLite, a local worker, and fixed conservative estimates. Use observed deltas to adjust estimates only after their behavior is understood. Concurrent manual use and meter delay make real remaining-allowance targets approximate.
- Live account tests must establish whether included-only unattended execution is available for the target setup. A passing simulation permits implementation and dry runs. It leaves unattended paid-capable configurations disabled.

For each implementation task, record its specification, acceptance IDs, dependencies, base and candidate commits, commands and results, and the next action in the branch handoff. Apply the repository's implementation, independent verification, review, and integration workflow before enabling the worker.

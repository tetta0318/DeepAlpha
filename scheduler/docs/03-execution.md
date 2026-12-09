# Phase 3. Codex execution and workload adapters

## Codex adapter

Keep the stdio session behind a typed adapter. Use one request ID per RPC and consume responses, notifications, and server requests on the same connection without blocking the reader. Correlate turn events by thread and turn ID. Handle a start notification arriving before the RPC response, duplicate terminal notifications, and unrelated events. Enforce request timeouts, size bounds, and cancellation deadlines. Isolate protocol output from stderr. Only allow the version-pinned methods and event schemas needed by this deployment. [Codex App Server lifecycle and transport](https://learn.chatgpt.com/docs/app-server)

Quota reads take the configured bucket from `rateLimitsByLimitId` when present. When it is absent, use the compatibility view only for an exact verified ID match. A map present without the expected bucket is a mismatch. Match required windows by the verified duration and mapping rules, independent of slot order. Duplicate or ambiguous matches, invalid or incomplete fields, changed auth identity, and unknown limit errors produce typed failures. An update notification can wake admission or monitoring, which still obtains a complete fresh read. Classify documented rate-limit errors and preserve any trusted retry deadline. Generic transport failure, authentication failure, insufficient allowance, and unsupported response are distinct reasons.

Create or resume a task's persisted thread using the configured workspace and profile. The same task can keep its thread and checkpoint across attempts. Before another launch, capture enough history identity to tell an earlier turn from the new one. When outcome recovery by thread is unreliable for the pinned version, require operator resolution for ambiguous sends. Apply per-turn settings explicitly, including standard speed, model, effort, structured output where supported, and the registered permissions. A timed-out turn requests `turn/interrupt`. Receipt of the interrupt acknowledgement alone leaves the attempt outstanding. Wait for correlated terminal evidence or enter reconciliation. The adapter never purchases credits, uses reset credits, changes accounts, or activates another billing route.

## Workload contract

A deployment registers trusted workload profiles by name and version. A profile defines its JSON input schema, authorized workspace root, sandbox and network policy, allowed execution profile, timeout and retry classes, slice definitions, and result validator. Validate before enqueue. Task payload fields cannot override the profile's authority. Treat untrusted content as task data. Pass only needed environment and inputs to the execution context. Scheduler state, credentials, and other projects must be outside task-writable scope. Handle approvals according to the configured profile. A request requiring authority beyond it is declined or reported as blocked.

| Input to a turn | Required contents |
| --- | --- |
| Task | Project, kind, goal, explicit scope, accepted output and completion criteria |
| Slice | A bounded subgoal, estimate for each mapped window, wall-clock limit and checkpoint requirements |
| Continuation | The last validated progress marker, artifact references, remaining work, and authorized workspace |
| Result | Versioned result status `completed`, `checkpointed`, or `blocked`, a concise summary, and task-scoped evidence. A checkpoint includes a validated progress marker and remaining work |

The workload profile supplies the slice catalog. The submitted task names the usable slices in preference order. At each dispatch, the adapter resolves the next subgoal from the immutable task and its current checkpoint. For example, a deployment with a registered `document-synthesis` profile can accept the following task. Estimates, timeout, and model selection come from that profile and the active catalog revision.

```json
{
  "schema_version": 1,
  "project_id": "handbook",
  "idempotency_key": "summarize-onboarding-v2",
  "workload": {"kind": "document-synthesis", "version": 1},
  "priority": 10,
  "dependencies": [],
  "deadline_at": null,
  "slices": ["whole-section", "one-source"],
  "payload": {
    "goal": "Summarize the onboarding checklist",
    "sources": ["orientation.md", "first-week.md"],
    "required_fields": ["summary", "source_references"]
  }
}
```

A `one-source` checkpoint records the completed source and evidence. A later turn can add another source or produce the final summary. Artifacts and checkpoint references remain scoped to that task, including when a new attempt adopts the previous progress.

Model output is evidence for the workload validator. Provider completion alone does not satisfy task acceptance criteria. Write large artifacts under the task workspace or a dedicated artifact directory, store stable relative references and digests, and verify containment and existence before committing the result. Use no automatic network or filesystem escalation. A result may propose follow-up work, which requires a task submission through the normal queue contract.

### Two initial workloads

- Read-only document synthesis validates a text artifact against specified input files and the required output fields. It can split a report into evidence collection and synthesis and continue from the saved evidence.
- DeepAlpha development receives repository, base commit, change scope, acceptance criteria, and verification commands from the integration. Create a task-isolated working location and return base/candidate references, diff, checks and status. Workflow handoffs to implementation, independent verification, review, and merge retain their repository rules. The scheduler does not infer those stages from Git status.

## Acceptance

- **P3.1** Recorded transcripts cover valid auth and multi-bucket reads, missing scopes and windows, changed identity, expired observations, early/duplicate/unrelated events, structured failures, interruption, and disconnect during dispatch.
- **P3.2** A fake workload cannot select an unregistered workspace or settings. Invalid artifacts and non-advancing checkpoints do not complete the task. Two different workload schemas share the same admission and queue code.
- **P3.3** After Phase 0 passes, one supervised task completes on the intended account and workload, produces a validated artifact and a settled record, and leaves an explainable next decision.

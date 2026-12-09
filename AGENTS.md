# Development workflow

## Scope and language

Until the scheduler is complete, start development when the user requests a feature or task. That request authorizes implementation, independent verification, review, and merge within the agreed scope. Continue through those stages without asking the user to approve each handoff.

Discuss design decisions, ask questions, and report results to the user in Japanese. Write design documents and agreed specifications in Japanese, keeping code identifiers, method names, reason codes and acceptance IDs as they are. Write task notes, commits, and agent-to-agent reviews in English.

## Design and task boundaries

The user and the design lead agree on expected behavior before implementation. Record decisions in the relevant design document. For each task, identify the specification, acceptance criteria, and dependencies. Choose a scope that can be verified and merged independently.

If an unresolved requirement affects behavior, or the agreed design needs to change, pause the affected work. The design lead explains the decision, options, and recommendation to the user. Continue independent work within the original request.

## Implementation and independent verification

- **Luna implements.** Work on a task branch, follow existing project conventions, add relevant unit tests, and commit the change. Record the base and candidate commits, the acceptance criteria, and the test commands and results. Independent tasks may proceed on separate branches while review is pending.
- **Sol verifies.** Derive test cases and expected results from the agreed design before inspecting Luna's implementation. Cover relevant normal, boundary, and failure cases. Run the checks against the candidate commit and record reproducible failures.
- **The design lead reviews.** Inspect the diff, Sol's results, and regression risks. Return actionable findings to Luna. After a fix, repeat the affected checks and review the updated candidate. Approval applies to the reviewed commit.

## Merge and handoff

Use a branch-based workflow without pull requests. After independent verification and approval, test the approved change together with the current main branch. Merge one task at a time. If main advances, repeat the integration check against the new tip. If conflict resolution changes the implementation, send the revised diff through verification and review before merging.

At each handoff, record the task state, last checked commit, test results, and next action so another session can continue accurately. Once the related tasks are merged, verify the feature end to end and report what works and any remaining issues to the user in Japanese.

## Communication language

Use Japanese for all communication with the user and for design documents. Use English for code, commits, and all communication between AI agents, including task assignments, handoffs, and reviews.

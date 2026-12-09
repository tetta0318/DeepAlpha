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

# Keeping context and token use small

Agents pay for every file they read, and every later step re-sends it. Design the project so that a task needs only a few small files, and work so that only those are read.

## How to work

- **Start from the map.** Before touching code in a component, read its `ARCHITECTURE.md` (for the scheduler: `scheduler/ARCHITECTURE.md`). Pick the modules the task needs from it. Do not read the whole tree to find out where something lives.
- **Search, then read ranges.** Locate code with `rg`/`grep` (names, reason codes, acceptance IDs) and read only the relevant line ranges. Read a whole file only when you will change most of it.
- **Read the cited spec section, not the whole document.** Task assignments name the design document and section; read that section and anything it links to explicitly.
- **Stay inside the task's file scope.** Every task assignment lists the files expected to change and the tests to run. If the work needs files outside that list, search them first, and record in the handoff why the scope grew.
- **Run tests narrowly, report briefly.** Run the tests for the touched component while iterating, and the full suite once before committing. Send long output to a file and look at the summary and failures only (`tail`, `grep`); always check the exit code. Never paste full logs into handoffs or reviews.
- **Review by diff, not by rereading.** Reviewers start from `git diff --stat` and the acceptance tests, then read only the hunks that carry risk (state changes, money/quota accounting, recovery, security). Verifiers derive their tests from the spec section, not from the implementation.
- **Keep handoffs short and structured:** task, base and candidate commits, acceptance IDs, files changed, test command and result (counts and exit code), open questions, next action. No narrative and no copied code.

## How to structure the code and documents

- **Small modules with one job.** Aim for at most 300 lines per module; 500 is the hard limit, and any exception is listed with its reason in `ARCHITECTURE.md`. Split by responsibility, not by phase or date.
- **Every module starts with a docstring** of one to three lines: what it does, its public entry points, and what it must not depend on. A reader should be able to decide from the docstring alone whether to open the rest.
- **Packages expose a public API** in `__init__.py`; other packages import only from it. No imports of `_private` names across modules. Dependency direction is fixed and enforced by a test.
- **Tests mirror the source layout** (`src/<pkg>/core/x.py` → `tests/core/test_x.py`), with shared fakes and builders in one support package. A change to one module should need one test file.
- **`ARCHITECTURE.md` is part of the change.** Any commit that adds, moves, splits or removes a module, or changes a public entry point, updates `ARCHITECTURE.md` in the same commit. Keep it to a table: module, responsibility, public entry points, depends on, where to change X. Target about 100–150 lines per component.
- **Design documents: one topic each, stable headings.** Record a decision once and link to it from elsewhere instead of repeating it. Keep acceptance IDs in the document that owns the behavior. Move superseded documents to `docs/archive/` and say what replaced them.
- **Keep the repository lean.** Do not commit generated files, logs, local state, virtual environments, IDE settings or large data. Test fixtures are the smallest sanitized samples that prove the case.

#!/usr/bin/env bash
# P4.3 portability check: copy ONLY scheduler/ to a clean directory outside DeepAlpha, install (or put it
# on PYTHONPATH when an offline install is impossible), run the fake-worker tests and a CLI smoke test from
# a different working directory, and prove that two unrelated workloads share one simulated allowance and
# write independent artifacts. Offline: no network, no Codex, no real turns.
#
# Environment: PYTHON (default python3; must have pytest), PORTABILITY_WORKDIR (default: a fresh temp dir),
#              PORTABILITY_TRY_INSTALL=0 to skip the install attempt.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"   # the scheduler/ directory being checked
PYTHON="${PYTHON:-python3}"
WORK="${PORTABILITY_WORKDIR:-$(mktemp -d "${TMPDIR:-/tmp}/scheduler-portability.XXXXXX")}"
CLEAN="$WORK/clean/scheduler"
ELSEWHERE="$WORK/elsewhere"
INSTANCE="$WORK/instance"

fail() { echo "PORTABILITY FAILED: $*" >&2; exit 1; }

mkdir -p "$CLEAN" "$ELSEWHERE" "$INSTANCE"
case "$(cd "$WORK" && pwd -P)/" in
  "$HERE"/*|*/DeepAlpha/*) fail "work directory $WORK is inside the source tree or a DeepAlpha checkout" ;;
esac

echo "== 1. copy only scheduler/ to $CLEAN"
tar -C "$HERE" --exclude=.venv --exclude=__pycache__ --exclude=.pytest_cache --exclude='*.egg-info' \
    --exclude=.git -cf - . | tar -C "$CLEAN" -xf -
[ -f "$CLEAN/pyproject.toml" ] && [ -d "$CLEAN/src/allowance_scheduler" ] || fail "copy is incomplete"
[ ! -e "$WORK/clean/docs" ] && [ ! -e "$WORK/clean/AGENTS.md" ] || fail "something besides scheduler/ was copied"

echo "== 2. install (offline) or fall back to PYTHONPATH"
MODE="pythonpath"
CLI=("$PYTHON" -m allowance_scheduler.ops.cli)
export PYTHONPATH="$CLEAN/src"
if [ "${PORTABILITY_TRY_INSTALL:-1}" = "1" ]; then
  if "$PYTHON" -m venv "$WORK/venv" >/dev/null 2>&1 \
     && "$WORK/venv/bin/python" -m pip install --quiet --no-index --no-build-isolation "$CLEAN" >"$WORK/install.log" 2>&1; then
    MODE="installed"
    CLI=("$WORK/venv/bin/scheduler")
    unset PYTHONPATH
  else
    echo "   offline install is impossible here (build backend 'setuptools' is not available without a network);"
    echo "   falling back to PYTHONPATH=$CLEAN/src. Reason: $(tail -n 1 "$WORK/install.log" 2>/dev/null || echo 'venv creation failed')"
  fi
fi
echo "   mode: $MODE"
cd "$ELSEWHERE"
LOCATION="$("$PYTHON" -c 'import allowance_scheduler, sys; print(allowance_scheduler.__file__)' 2>/dev/null || true)"
if [ "$MODE" = "installed" ]; then
  LOCATION="$("$WORK/venv/bin/python" -c 'import allowance_scheduler; print(allowance_scheduler.__file__)')"
fi
case "$LOCATION" in "$CLEAN"/*|"$WORK/venv"/*) ;; *) fail "package imported from $LOCATION, not from the clean copy" ;; esac
echo "   package location: $LOCATION"

echo "== 3. fake-worker tests from $ELSEWHERE"
PYTHONPATH="$CLEAN/src" PORTABILITY_INNER=1 "$PYTHON" -m pytest -q -p no:cacheprovider \
  "$CLEAN/tests/core/test_worker.py" "$CLEAN/tests/core/test_acceptance.py"

echo "== 4. CLI smoke: two unrelated workloads, one simulated allowance"
"$PYTHON" - "$INSTANCE" <<'PY'
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
(root / "scenario.json").write_text(json.dumps({"usage_percent_by_workload": {"sim-notes": 2, "sim-report": 3}}))
(root / "scheduler.json").write_text(json.dumps({
    "config_version": 1, "provider": "fake", "fake_scenario": "scenario.json",
    "paths": {"state_dir": "state", "artifact_root": "artifacts"},
    "policy": {"revision": "p1", "timezone": "Asia/Tokyo", "allowed_days": [0, 1, 2, 3, 4, 5, 6],
               "reserves_bp": {"short": 1000, "weekly": 1000}, "weekly_window_key": "weekly",
               "scope_id": "default", "mapping_revision": "sim-1"},
    "workloads": ["sim-notes", "sim-report"],
    "execution_profile": {"model": "gpt-sim", "effort": "medium", "service_tier": "default"}}))
for project, kind, key in (("project-alpha", "sim-notes", "notes-1"), ("project-beta", "sim-report", "report-1")):
    (root / f"{key}.json").write_text(json.dumps({
        "schema_version": 1, "project_id": project, "idempotency_key": key, "workload": {"kind": kind, "version": 1},
        "slices": ["small"], "payload": {"topic": f"{project} topic"}}))
PY
SCHED=("${CLI[@]}" --config "$INSTANCE/scheduler.json" --json)
"${SCHED[@]}" enqueue "$INSTANCE/notes-1.json" >/dev/null
"${SCHED[@]}" enqueue "$INSTANCE/report-1.json" >/dev/null
"${SCHED[@]}" run --dry-run >/dev/null
"${SCHED[@]}" run --exit-when-empty >"$WORK/run.jsonl"
"${SCHED[@]}" status --all --metrics >"$WORK/status.json"

"$PYTHON" - "$INSTANCE" "$WORK/status.json" <<'PY'
import hashlib, json, pathlib, sqlite3, sys
root, status = pathlib.Path(sys.argv[1]), json.loads(pathlib.Path(sys.argv[2]).read_text())
assert status["simulation"] is True and status["tasks"]["counts"] == {"succeeded": 2}, status["tasks"]
db = sqlite3.connect(root / "state" / "scheduler.db")
db.row_factory = sqlite3.Row
assert db.execute("SELECT COUNT(*) FROM scope").fetchone()[0] == 1, "more than one allowance scope"
rows = db.execute("SELECT a.attempt_id, a.task_id, a.baseline_observation_id, l.scope_id, l.charged_bp, t.workload_kind, "
                  "t.project_id FROM attempt a JOIN ledger l USING (attempt_id) JOIN task t USING (task_id) "
                  "ORDER BY a.claimed_at").fetchall()
assert len(rows) == 2 and {r["scope_id"] for r in rows} == {"default"}
charges = {r["workload_kind"]: r["charged_bp"] for r in rows}
assert charges == {"sim-notes": 200, "sim-report": 300}, charges
# one budget: the second attempt was admitted against a meter that already contained the first one's use
first, second = rows
base = json.loads(db.execute("SELECT payload_json FROM observation WHERE observation_id=?",
                             (second["baseline_observation_id"],)).fetchone()[0])
assert base["windows"]["weekly"]["used_bp"] == first["charged_bp"], base["windows"]["weekly"]
final_used = status["metrics"]["allowance_left"]["weekly"]["used_bp"]
assert final_used == first["charged_bp"] + second["charged_bp"] == 500, final_used
assert status["ledger"]["charged_bp"] == 500 and status["ledger"]["entries"] == 2
# independent artifacts: separate roots, separate task directories, verified digests, no cross references
art = root / "artifacts"
files = sorted(art.rglob("result.json"))
assert len(files) == 2 and files[0].parent.parent != files[1].parent.parent, files
bodies = [json.loads(f.read_text()) for f in files]
assert {b["workload"] for b in bodies} == {"sim-notes", "sim-report"} and bodies[0]["task_id"] != bodies[1]["task_id"]
for f, b in zip(files, bodies):
    assert f.parent.name == b["task_id"] and f.parent.parent.name == b["workload"]
    other = [x for x in bodies if x is not b][0]
    assert other["task_id"] not in f.read_text() and other["topic"] not in f.read_text()
checkpoints = [json.loads(r[0]) for r in db.execute("SELECT checkpoint_json FROM task")]
for cp in checkpoints:
    (ref,) = cp["artifacts"]
    task_dir = ref["path"].split("/")[0]
    kind_dir = next(p for p in art.iterdir() if (p / task_dir).is_dir())
    assert hashlib.sha256((kind_dir / ref["path"]).read_bytes()).hexdigest() == ref["sha256"]
print("smoke assertions passed: one scope, one budget (500 bp), two independent artifacts")
PY
echo "PORTABILITY OK (mode: $MODE, workdir: $WORK)"

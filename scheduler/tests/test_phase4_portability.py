"""P4.3: the scheduler/ directory works when copied alone outside DeepAlpha (runs scripts/portability_check.sh)."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "portability_check.sh"


@pytest.mark.portability
@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("tar") is None, reason="needs bash and tar")
def test_isolated_copy_runs_fake_worker_tests_and_a_two_workload_cli_smoke(tmp_path):
    env = {**os.environ, "PYTHON": sys.executable, "PORTABILITY_WORKDIR": str(tmp_path / "work")}
    env.pop("PYTHONPATH", None)
    proc = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, env=env, timeout=180, cwd=str(tmp_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "PORTABILITY OK" in proc.stdout and "smoke assertions passed" in proc.stdout
    assert "passed" in proc.stdout  # the copied fake-worker tests ran
    clean = tmp_path / "work" / "clean"
    assert sorted(p.name for p in clean.iterdir()) == ["scheduler"]  # only scheduler/ was copied
    assert not (clean / "scheduler" / ".venv").exists()

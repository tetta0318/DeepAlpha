"""The built-in `window-kickstart` workload: one tiny read-only turn that starts an idle short window.
Public: KickstartWorkload, kickstart_profile. Imports workloads, core types, interfaces and epoch; never ops, codex or sim.
"""

from __future__ import annotations

import os
from typing import Any

from ..core.policy import KICKSTART_KIND
from ..core.taskqueue import RetryPolicy
from ..interfaces import ExecutionProfile, ResultStatus, TurnContext, WorkloadFailure, WorkloadFailureKind, WorkloadResult
from .registry import ProfiledWorkload, SliceDef, WorkloadProfile

KICKSTART_PROMPT = "Reply with exactly the two letters OK and nothing else. Do not read, write or run anything."
KICKSTART_INPUT_SCHEMA: dict[str, Any] = {"type": "object", "additionalProperties": False, "properties": {}}


def kickstart_profile(*, workspace_root: str, artifact_root: str, execution: ExecutionProfile,
                      timeout_s: float = 300.0) -> WorkloadProfile:
    slices = {"kickstart": SliceDef("kickstart", {"short": 50, "weekly": 20}, int(timeout_s),
                                    "Reply OK; the only purpose is to start the short window.")}
    return WorkloadProfile(
        kind=KICKSTART_KIND, version=1, input_schema=KICKSTART_INPUT_SCHEMA, workspace_root=workspace_root,
        artifact_root=os.path.join(artifact_root, KICKSTART_KIND), sandbox="read-only", network=False,
        execution=execution, timeout_s=timeout_s,
        retry=RetryPolicy(failure_retry_limit=0, transient_retry_limit=0, max_started_turns=1), slices=slices,
        catalog_revision="kickstart-1", repeat_safe=True)


class KickstartWorkload(ProfiledWorkload):
    """Built-in `window-kickstart`: a read-only turn that only has to start the short window.

    Internal: the scheduler enqueues it under the reserved project; users cannot submit it. Any completed
    turn is accepted and no artifact is produced. `simulation` adds the setting the fake executor reads.
    """

    internal = True

    def __init__(self, profile: WorkloadProfile, *, simulation: bool = False) -> None:
        super().__init__(profile)
        self.simulation = simulation

    def prepare_context(self, task_id, attempt_id, payload, slice_name, checkpoint):
        failure = self.validate_input(payload)
        if failure is not None:
            return failure
        if slice_name not in self.profile.slices:
            return WorkloadFailure(WorkloadFailureKind.UNAUTHORIZED, f"slice {slice_name!r} is not in the catalog")
        os.makedirs(self.profile.workspace_root, mode=0o700, exist_ok=True)
        settings = dict(self.profile.turn_settings(None))
        if self.simulation:
            settings["sim_workload"] = KICKSTART_KIND
        return TurnContext(self.profile.workspace_root, KICKSTART_PROMPT, settings)

    def validate_result(self, task_id, attempt_id, payload, checkpoint, output):
        return WorkloadResult(ResultStatus.COMPLETED, "window kickstart turn completed")

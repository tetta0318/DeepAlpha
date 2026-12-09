"""The simulated `sim-notes` / `sim-report` workloads: deterministic, host-written artifacts, no model.
Public: SimWorkload, sim_profile. Imports sim and interfaces (never the store, codex or ops).
"""

from __future__ import annotations

import json
import os
from typing import Any, Mapping

from ..core.taskqueue import RetryPolicy
from ..interfaces import (
    ExecutionProfile,
    ResultStatus,
    TurnContext,
    WorkloadFailure,
    WorkloadFailureKind,
    WorkloadResult,
)
from ..workloads.registry import ProfiledWorkload, SliceDef, WorkloadProfile, write_artifact

SIM_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["topic"],
    "properties": {"topic": {"type": "string", "minLength": 1, "maxLength": 200},
                   "steps": {"type": "integer", "minimum": 1, "maximum": 10}},
}
_SIM_ESTIMATES = {
    "sim-notes": {"small": {"short": 100, "weekly": 50}, "large": {"short": 400, "weekly": 300}},
    "sim-report": {"small": {"short": 150, "weekly": 80}, "large": {"short": 600, "weekly": 500}},
}


def sim_default_slices(kind: str) -> dict[str, SliceDef]:
    return {name: SliceDef(name, dict(est), 600, f"Simulated {name} slice for {kind}")
            for name, est in _SIM_ESTIMATES[kind].items()}


def sim_profile(kind: str, *, workspace_root: str, artifact_root: str, execution: ExecutionProfile,
                slices: Mapping[str, SliceDef] | None = None) -> WorkloadProfile:
    return WorkloadProfile(
        kind=kind, version=1, input_schema=SIM_INPUT_SCHEMA, workspace_root=workspace_root,
        artifact_root=os.path.join(artifact_root, kind), sandbox="read-only", network=False, execution=execution,
        timeout_s=600.0, retry=RetryPolicy(), slices=dict(slices or sim_default_slices(kind)),
        catalog_revision="sim-1", repeat_safe=True)


class SimWorkload(ProfiledWorkload):
    """A deterministic workload for simulation: writes one artifact per task under its own root."""

    def details_schema(self, payload):  # not used: results are produced host-side
        return {"type": "object"}

    def resolve_workspace(self, task_id, payload):
        return self.profile.workspace_root

    def build_prompt(self, task_id, payload, slice_def, checkpoint):
        return f"[simulation] {self.kind} task {task_id}: {payload['topic']} ({slice_def.name})"

    def prepare_context(self, task_id, attempt_id, payload, slice_name, checkpoint):
        failure = self.validate_input(payload)
        if failure is not None:
            return failure
        slice_def = self.profile.slices.get(slice_name)
        if slice_def is None:
            return WorkloadFailure(WorkloadFailureKind.UNAUTHORIZED, f"slice {slice_name!r} is not in the catalog")
        settings = {**self.profile.turn_settings(None), "sim_workload": self.kind}
        return TurnContext(self.profile.workspace_root, self.build_prompt(task_id, payload, slice_def, checkpoint),
                           settings)

    def validate_result(self, task_id, attempt_id, payload, checkpoint, output):
        steps = payload.get("steps", 1)
        done = int(checkpoint.progress_marker.split("-")[1]) if checkpoint and checkpoint.progress_marker else 0
        done += 1
        if done < steps:
            return WorkloadResult(ResultStatus.CHECKPOINTED, f"simulated step {done}", progress_marker=f"step-{done}",
                                  remaining_work=f"{steps - done} more step(s)")
        directory = self.task_artifact_dir(task_id)
        if isinstance(directory, WorkloadFailure):
            return directory
        body = {"simulation": True, "workload": self.kind, "task_id": task_id, "topic": payload["topic"],
                "steps": steps}
        try:
            ref = write_artifact(self.profile.artifact_root, f"{task_id}/result.json",
                                 (json.dumps(body, indent=2, sort_keys=True) + "\n").encode())
        except (OSError, ValueError) as exc:
            return WorkloadFailure(WorkloadFailureKind.TRANSIENT, f"artifact write failed: {type(exc).__name__}", True)
        return WorkloadResult(ResultStatus.COMPLETED, "simulated result", artifacts=(ref,))

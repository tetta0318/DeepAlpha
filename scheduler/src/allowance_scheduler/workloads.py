"""Phase 3: workload profiles, the registry, submission parsing, and the result contract.

A deployment registers trusted `WorkloadProfile`s by (kind, version). A profile owns every piece
of authority: input schema, workspace and artifact roots, sandbox and network policy, the allowed
execution profile, timeout and retry classes, the slice catalog and `repeat_safe`. Task payloads
are *data*: `ProfiledWorkload.prepare_context` re-validates the payload against the profile's
schema (additionalProperties false) and never reads settings, paths or models from it.

The small JSON-schema validator below supports exactly the keywords the profiles need; a profile
using any other keyword fails at registration instead of being silently unenforced.

Result contract (`result_version` 1): `status` completed|checkpointed|blocked, `summary`,
`evidence`, plus a workload-specific `details` object. A checkpoint carries a progress marker and
remaining work. Artifacts are `{"path": relative, "sha256": hex}` refs scoped to the task and are
verified for containment (no `..`, no symlinks) and digest before a result is accepted.
Follow-up work proposals are recorded in the result evidence and never enqueued automatically.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any, Mapping, Sequence

from .contract import ExecutionProfile
from .interfaces import (
    ResultStatus,
    TurnContext,
    WorkloadFailure,
    WorkloadFailureKind,
    WorkloadResult,
)
from .policy import SliceSpec
from .taskqueue import RetryPolicy, TaskRequest

RESULT_VERSION = 1
MAX_OUTPUT_TEXT = 1_000_000
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

# ----------------------------------------------------------- schema validator

_SUPPORTED = {"type", "properties", "required", "additionalProperties", "items", "enum", "const", "minItems",
              "maxItems", "uniqueItems", "minLength", "maxLength", "pattern", "minimum", "maximum",
              "description", "title"}
_TYPES = {"object", "array", "string", "integer", "number", "boolean", "null"}


class SchemaError(ValueError):
    """A profile schema uses a keyword this validator does not enforce."""


def check_schema(schema: Any, path: str = "$") -> None:
    if not isinstance(schema, Mapping):
        raise SchemaError(f"{path}: schema must be an object")
    unknown = sorted(set(schema) - _SUPPORTED)
    if unknown:
        raise SchemaError(f"{path}: unsupported schema keywords {unknown}")
    kinds = schema.get("type")
    if kinds is not None:
        for kind in ([kinds] if isinstance(kinds, str) else list(kinds)):
            if kind not in _TYPES:
                raise SchemaError(f"{path}: unknown type {kind!r}")
    for name, sub in (schema.get("properties") or {}).items():
        check_schema(sub, f"{path}.{name}")
    if isinstance(schema.get("additionalProperties"), Mapping):
        check_schema(schema["additionalProperties"], f"{path}.*")
    if "items" in schema:
        check_schema(schema["items"], f"{path}[]")
    if "pattern" in schema:
        re.compile(schema["pattern"])


def _is(value: Any, kind: str) -> bool:
    if kind == "object":
        return isinstance(value, dict)
    if kind == "array":
        return isinstance(value, list)
    if kind == "string":
        return isinstance(value, str)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return value is None


def _same(a: Any, b: Any) -> bool:
    return type(a) is type(b) and a == b


def validate_json(value: Any, schema: Mapping[str, Any], path: str = "$", limit: int = 20) -> list[str]:
    errors: list[str] = []
    _validate(value, schema, path, errors, limit)
    return errors


def _validate(value: Any, schema: Mapping[str, Any], path: str, errors: list[str], limit: int) -> None:
    if len(errors) >= limit:
        return
    kinds = schema.get("type")
    if kinds is not None:
        names = [kinds] if isinstance(kinds, str) else list(kinds)
        if not any(_is(value, k) for k in names):
            errors.append(f"{path}: expected {'|'.join(names)}")
            return
    if "enum" in schema and not any(_same(value, e) for e in schema["enum"]):
        errors.append(f"{path}: not one of the allowed values")
    if "const" in schema and not _same(value, schema["const"]):
        errors.append(f"{path}: must equal the required constant")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            errors.append(f"{path}: too short")
        if len(value) > schema.get("maxLength", 1 << 60):
            errors.append(f"{path}: too long")
        if "pattern" in schema and re.fullmatch(schema["pattern"], value) is None:
            errors.append(f"{path}: does not match the required pattern")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: below the minimum")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: above the maximum")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            errors.append(f"{path}: too few items")
        if len(value) > schema.get("maxItems", 1 << 60):
            errors.append(f"{path}: too many items")
        if schema.get("uniqueItems"):
            seen = [json.dumps(v, sort_keys=True) for v in value]
            if len(set(seen)) != len(seen):
                errors.append(f"{path}: items must be unique")
        if "items" in schema:
            for i, item in enumerate(value):
                _validate(item, schema["items"], f"{path}[{i}]", errors, limit)
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for name in schema.get("required", ()):
            if name not in value:
                errors.append(f"{path}.{name}: required")
        extra = schema.get("additionalProperties", True)
        for name, item in value.items():
            if name in props:
                _validate(item, props[name], f"{path}.{name}", errors, limit)
            elif extra is False:
                errors.append(f"{path}.{name}: additional property not allowed")
            elif isinstance(extra, Mapping):
                _validate(item, extra, f"{path}.{name}", errors, limit)


# ---------------------------------------------------------------- artifacts


def safe_relpath(value: Any) -> str | None:
    """A normalized relative POSIX path without `..`, `.`, empty parts, backslashes or NULs; else None."""
    if not isinstance(value, str) or not value or "\x00" in value or "\\" in value or len(value) > 1024:
        return None
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in ("", ".", "..") for part in value.split("/")) or str(path) != value:
        return None
    return value


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def artifact_ref(base_dir: str, rel_path: str) -> dict[str, str]:
    """Build a ref for an existing file; raises ValueError when it would not verify."""
    ref = {"path": rel_path, "sha256": sha256_file(os.path.join(base_dir, rel_path))}
    errors = verify_artifacts(base_dir, [ref])
    if errors:
        raise ValueError(errors[0])
    return ref


def verify_artifacts(base_dir: str, refs: Any, *, required_prefix: str | None = None) -> list[str]:
    """Containment, existence and digest checks. Symlinks anywhere in the chain are refused."""
    if not isinstance(refs, (list, tuple)):
        return ["artifacts must be a list"]
    errors: list[str] = []
    base = os.path.realpath(base_dir)
    for i, ref in enumerate(refs):
        tag = f"artifact[{i}]"
        if not isinstance(ref, Mapping) or set(ref) != {"path", "sha256"}:
            errors.append(f"{tag}: must have exactly path and sha256")
            continue
        rel, digest = safe_relpath(ref["path"]), ref["sha256"]
        if rel is None:
            errors.append(f"{tag}: path is not a safe relative path")
            continue
        if required_prefix is not None and rel.split("/")[0] != required_prefix:
            errors.append(f"{tag}: path is outside the task scope")
            continue
        if not isinstance(digest, str) or not SHA256_RE.match(digest):
            errors.append(f"{tag}: sha256 is malformed")
            continue
        full = os.path.join(base, rel)
        if os.path.realpath(full) != full:  # a symlink (or `..` trick) anywhere in the chain
            errors.append(f"{tag}: path escapes or traverses a link")
            continue
        if not os.path.isfile(full):
            errors.append(f"{tag}: file is missing")
            continue
        if sha256_file(full) != digest:
            errors.append(f"{tag}: digest mismatch")
    return errors


def write_artifact(base_dir: str, rel_path: str, data: bytes) -> dict[str, str]:
    """Atomically write `rel_path` under `base_dir` (host-side code) and return its verified ref."""
    rel = safe_relpath(rel_path)
    if rel is None:
        raise ValueError("unsafe artifact path")
    base = os.path.realpath(base_dir)
    target = os.path.join(base, rel)
    os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
    tmp = f"{target}.tmp-{os.getpid()}"
    with open(tmp, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, target)
    return artifact_ref(base, rel)


# ------------------------------------------------------------------ profiles


@dataclass(frozen=True)
class SliceDef:
    name: str
    estimates_bp: Mapping[str, int]  # per mapped window key
    wall_clock_s: int
    subgoal: str
    checkpoint_required: bool = False  # the slice must end in a checkpoint unless it finishes the task

    def spec(self) -> SliceSpec:
        return SliceSpec(self.name, dict(self.estimates_bp))


@dataclass(frozen=True)
class WorkloadProfile:
    kind: str
    version: int
    input_schema: Mapping[str, Any]
    workspace_root: str  # authorized root; every task workspace is this or a child of it
    artifact_root: str  # outside the task-writable scope
    sandbox: str  # "read-only" | "workspace-write"
    network: bool
    execution: ExecutionProfile
    timeout_s: float
    retry: RetryPolicy
    slices: Mapping[str, SliceDef]
    catalog_revision: str
    repeat_safe: bool
    approval_policy: str = "never"

    def __post_init__(self) -> None:
        if not self.kind or self.version < 1:
            raise ValueError("kind and a positive version are required")
        check_schema(self.input_schema)
        if self.input_schema.get("additionalProperties") is not False:
            raise ValueError("input schema must set additionalProperties false")
        if self.sandbox not in ("read-only", "workspace-write"):
            raise ValueError("sandbox must be read-only or workspace-write")
        if not self.slices or any(name != d.name for name, d in self.slices.items()):
            raise ValueError("slice catalog must be non-empty and keyed by slice name")
        if self.timeout_s <= 0:
            raise ValueError("timeout must be positive")
        root, art = os.path.realpath(self.workspace_root), os.path.realpath(self.artifact_root)
        if art == root or art.startswith(root + os.sep) or root.startswith(art + os.sep):
            raise ValueError("artifact root and workspace root must not overlap")
        object.__setattr__(self, "workspace_root", root)
        object.__setattr__(self, "artifact_root", art)

    def turn_settings(self, output_schema: Mapping[str, Any] | None) -> dict[str, Any]:
        """Per-turn settings, always from the profile, never from a payload."""
        settings: dict[str, Any] = {
            "model": self.execution.model, "effort": self.execution.effort,
            "service_tier": self.execution.service_tier, "sandbox": self.sandbox, "network": self.network,
            "approval_policy": self.approval_policy,
        }
        if output_schema is not None:
            settings["output_schema"] = dict(output_schema)
        return settings


# ------------------------------------------------------------- result handling


def parse_json_text(text: str) -> Mapping[str, Any] | None:
    stripped = text.strip()
    if len(stripped) > MAX_OUTPUT_TEXT:
        return None
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", stripped, flags=re.DOTALL)
    if fence:
        stripped = fence.group(1)
    try:
        value = json.loads(stripped)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def extract_result_object(output: Any) -> Mapping[str, Any] | None:
    """Accepts the `CodexExecutor` output, a bare JSON string, or an already-parsed result object."""
    if isinstance(output, str):
        return parse_json_text(output)
    if isinstance(output, Mapping):
        if isinstance(output.get("structured"), Mapping):
            return output["structured"]
        if "final_text" in output:
            text = output["final_text"]
            return parse_json_text(text) if isinstance(text, str) else None
        if "result_version" in output:
            return output
    return None


def envelope_schema(details_schema: Mapping[str, Any]) -> dict[str, Any]:
    """Strict-mode friendly result schema (every property required, no additional properties)."""
    return {
        "type": "object", "additionalProperties": False,
        "required": ["result_version", "status", "summary", "evidence", "progress_marker", "remaining_work",
                     "follow_up_proposals", "details"],
        "properties": {
            "result_version": {"type": "integer", "enum": [RESULT_VERSION]},
            "status": {"type": "string", "enum": [s.value for s in ResultStatus]},
            "summary": {"type": "string", "minLength": 1, "maxLength": 4000},
            "evidence": {"type": "array", "maxItems": 50, "items": {"type": "string", "maxLength": 2000}},
            "progress_marker": {"type": ["string", "null"], "maxLength": 200},
            "remaining_work": {"type": ["string", "null"], "maxLength": 4000},
            "follow_up_proposals": {"type": "array", "maxItems": 20, "items": {"type": "string", "maxLength": 2000}},
            "details": dict(details_schema),
        },
    }


def invalid_output(detail: str, retryable: bool = True) -> WorkloadFailure:
    return WorkloadFailure(WorkloadFailureKind.INVALID_OUTPUT, detail, retryable)


def invalid_input(detail: str) -> WorkloadFailure:
    return WorkloadFailure(WorkloadFailureKind.INVALID_INPUT, detail, False)


def parse_envelope(output: Any, details_schema: Mapping[str, Any]) -> dict[str, Any] | WorkloadFailure:
    obj = extract_result_object(output)
    if obj is None:
        return invalid_output("model output is not a JSON result object")
    errors = validate_json(obj, envelope_schema(details_schema))
    if errors:
        return invalid_output("result contract violation: " + "; ".join(errors[:5]))
    status = obj["status"]
    if status == "checkpointed" and not (obj["progress_marker"] or "").strip():
        return invalid_output("a checkpoint needs a progress marker")
    if status in ("checkpointed", "blocked") and not (obj["remaining_work"] or "").strip():
        return invalid_output(f"a {status} result needs remaining work or the required action")
    return dict(obj)


def result_evidence(envelope: Mapping[str, Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    return {**extra, "task_evidence": list(envelope["evidence"]),
            "follow_up_proposals": list(envelope["follow_up_proposals"])}  # recorded only, never enqueued


# ------------------------------------------------------------------- workload


class ProfiledWorkload:
    """Base class: validation and context building bound to a `WorkloadProfile`."""

    internal = False  # True: created only by the scheduler itself, never accepted from a submission

    def __init__(self, profile: WorkloadProfile) -> None:
        self.profile = profile
        self.kind = profile.kind
        self.version = profile.version
        self.repeat_safe = profile.repeat_safe

    # hooks ---------------------------------------------------------------
    def check_input(self, payload: Mapping[str, Any]) -> WorkloadFailure | None:
        return None

    def details_schema(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        raise NotImplementedError

    def resolve_workspace(self, task_id: str, payload: Mapping[str, Any]) -> str | WorkloadFailure:
        raise NotImplementedError

    def build_prompt(self, task_id: str, payload: Mapping[str, Any], slice_def: SliceDef,
                     checkpoint: WorkloadResult | None) -> str | WorkloadFailure:
        raise NotImplementedError

    def finish(self, task_id: str, attempt_id: str, payload: Mapping[str, Any], checkpoint: WorkloadResult | None,
               envelope: dict[str, Any]) -> WorkloadResult | WorkloadFailure:
        raise NotImplementedError

    # Workload protocol -----------------------------------------------------
    def validate_input(self, payload: Mapping[str, Any]) -> WorkloadFailure | None:
        if not isinstance(payload, Mapping):
            return invalid_input("payload must be an object")
        errors = validate_json(dict(payload), self.profile.input_schema)
        if errors:
            return invalid_input("; ".join(errors[:5]))
        return self.check_input(payload)

    def task_artifact_dir(self, task_id: str) -> str | WorkloadFailure:
        if not TASK_ID_RE.match(task_id):
            return WorkloadFailure(WorkloadFailureKind.UNAUTHORIZED, "task id is not a safe path component")
        path = os.path.join(self.profile.artifact_root, task_id)
        os.makedirs(self.profile.artifact_root, mode=0o700, exist_ok=True)
        if os.path.lexists(path) and os.path.realpath(path) != path:
            return WorkloadFailure(WorkloadFailureKind.UNAUTHORIZED, "task artifact directory is a link")
        os.makedirs(path, mode=0o700, exist_ok=True)
        return path

    def prepare_context(self, task_id: str, attempt_id: str, payload: Mapping[str, Any], slice_name: str,
                        checkpoint: WorkloadResult | None) -> TurnContext | WorkloadFailure:
        failure = self.validate_input(payload)  # a tampered stored payload gets no authority either
        if failure is not None:
            return failure
        if not TASK_ID_RE.match(task_id):
            return WorkloadFailure(WorkloadFailureKind.UNAUTHORIZED, "task id is not a safe path component")
        slice_def = self.profile.slices.get(slice_name)
        if slice_def is None:
            return WorkloadFailure(WorkloadFailureKind.UNAUTHORIZED, f"slice {slice_name!r} is not in the catalog")
        workspace = self.resolve_workspace(task_id, payload)
        if isinstance(workspace, WorkloadFailure):
            return workspace
        real = os.path.realpath(workspace)
        root = self.profile.workspace_root
        if real != root and not real.startswith(root + os.sep):
            return WorkloadFailure(WorkloadFailureKind.UNAUTHORIZED, "workspace is outside the authorized root")
        prompt = self.build_prompt(task_id, payload, slice_def, checkpoint)
        if isinstance(prompt, WorkloadFailure):
            return prompt
        return TurnContext(real, prompt, self.profile.turn_settings(envelope_schema(self.details_schema(payload))))

    def validate_result(self, task_id: str, attempt_id: str, payload: Mapping[str, Any],
                        checkpoint: WorkloadResult | None, output: Any) -> WorkloadResult | WorkloadFailure:
        envelope = parse_envelope(output, self.details_schema(payload))
        if isinstance(envelope, WorkloadFailure):
            return envelope
        return self.finish(task_id, attempt_id, payload, checkpoint, envelope)


# ------------------------------------------------------------------- registry


class WorkloadRegistry:
    def __init__(self) -> None:
        self._workloads: dict[tuple[str, int], ProfiledWorkload] = {}

    def register(self, workload: ProfiledWorkload) -> ProfiledWorkload:
        key = (workload.kind, workload.version)
        if key in self._workloads:
            raise ValueError(f"workload {key} is already registered")
        self._workloads[key] = workload
        return workload

    def get(self, kind: str, version: int) -> ProfiledWorkload | None:
        return self._workloads.get((kind, version))

    def as_mapping(self) -> dict[tuple[str, int], ProfiledWorkload]:
        """The shape `Worker(..., workloads=...)` and `TaskQueue.enqueue(workloads=...)` expect."""
        return dict(self._workloads)

    def profiles(self) -> list[WorkloadProfile]:
        return [w.profile for w in self._workloads.values()]


# ------------------------------------------------------------ task submission


class SubmissionError(ValueError):
    """The submitted task is malformed or not authorized by a registered profile."""


_SUBMISSION_KEYS = {"schema_version", "project_id", "idempotency_key", "workload", "priority", "dependencies",
                    "deadline_at", "slices", "payload"}
_SUBMISSION_REQUIRED = {"schema_version", "project_id", "idempotency_key", "workload", "slices", "payload"}


def _name(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise SubmissionError(f"{what} must be a non-empty string")
    return value


def parse_task_submission(submission: Any, registry: WorkloadRegistry, *, scope_id: str = "default") -> TaskRequest:
    """Submission JSON (docs/03-execution.md) -> `TaskRequest`, slices resolved from the active catalog."""
    if not isinstance(submission, Mapping):
        raise SubmissionError("submission must be an object")
    unknown = sorted(set(submission) - _SUBMISSION_KEYS)
    if unknown:
        raise SubmissionError(f"unknown submission fields: {unknown}")
    missing = sorted(_SUBMISSION_REQUIRED - set(submission))
    if missing:
        raise SubmissionError(f"missing submission fields: {missing}")
    version = submission["schema_version"]
    if isinstance(version, bool) or version != 1:
        raise SubmissionError("unsupported schema_version")
    project_id = _name(submission["project_id"], "project_id")
    key = _name(submission["idempotency_key"], "idempotency_key")
    workload = submission["workload"]
    if not isinstance(workload, Mapping) or set(workload) != {"kind", "version"} \
            or not isinstance(workload["kind"], str) or isinstance(workload["version"], bool) \
            or not isinstance(workload["version"], int):
        raise SubmissionError("workload must be {kind, version}")
    impl = registry.get(workload["kind"], workload["version"])
    if impl is None or getattr(impl, "internal", False):  # internal workloads look unregistered to users
        raise SubmissionError(f"workload {workload['kind']!r} v{workload['version']} is not registered")
    priority = submission.get("priority", 0)
    if isinstance(priority, bool) or not isinstance(priority, int) or not 0 <= priority <= 99:
        raise SubmissionError("priority must be an integer in [0, 99]")
    deps = submission.get("dependencies", [])
    if not isinstance(deps, list) or not all(isinstance(d, str) and d for d in deps):
        raise SubmissionError("dependencies must be a list of task ids")
    deadline = None
    if submission.get("deadline_at") is not None:
        raw = submission["deadline_at"]
        try:
            deadline = datetime.fromisoformat(raw) if isinstance(raw, str) else None
        except ValueError:
            deadline = None
        if deadline is None or deadline.tzinfo is None:
            raise SubmissionError("deadline_at must be an ISO-8601 instant with a UTC offset, or null")
        deadline = deadline.astimezone(timezone.utc)
    names = submission["slices"]
    if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
        raise SubmissionError("slices must be a non-empty list of slice names")
    if len(set(names)) != len(names):
        raise SubmissionError("slice names must be distinct")
    catalog = impl.profile.slices
    unknown_slices = [n for n in names if n not in catalog]
    if unknown_slices:
        raise SubmissionError(f"slices not in the catalog: {unknown_slices}")
    failure = impl.validate_input(submission["payload"])
    if failure is not None:
        raise SubmissionError(f"invalid payload: {failure.detail}")
    return TaskRequest(
        project_id=project_id, idempotency_key=key, workload_kind=impl.kind, workload_version=impl.version,
        payload=dict(submission["payload"]), slices=[catalog[n].spec() for n in names], priority=priority,
        deadline=deadline, retry=impl.profile.retry, dependencies=tuple(deps), scope_id=scope_id)

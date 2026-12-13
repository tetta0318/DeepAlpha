"""Build and validate root, child and resumed slice specs using only the standard library."""

from collections.abc import Mapping, Sequence
from uuid import UUID

SPEC_KEYS = frozenset({
    "spec_version", "task_id", "cycle", "slice_id", "kind", "parent_slice_id", "question",
    "inputs", "outputs", "allowed_actions", "allowed_child_kinds", "child_inputs", "completion",
})
ROLES = ("brief", "attachment", "child_result", "material")
ACTIONS = ("spawn", "answer", "stop")
CHILD_KINDS = ("research", "thought")
RESEARCH_OUTPUTS = ["summary", "source_references"]
THOUGHT_OUTPUTS = ["summary", "decision_json", "source_references"]
RESEARCH_COMPLETION = ["出典付きで問いに答える。資料にない事実を補わない。"]
THOUGHT_COMPLETION = [
    "資料だけで答えられるなら回答する。",
    "不足があれば、調べられる具体的な子の問いに分ける。",
    "続行できない場合は確認できた範囲と理由を示す。",
]
BRIEF_LABEL = "目的・問いの資料"


class SliceSpecError(ValueError):
    """A slice spec violates the contract."""


def _uuid4(value: object, field: str) -> None:
    try:
        ok = isinstance(value, str) and UUID(value).version == 4 and str(UUID(value)) == value
    except ValueError:
        ok = False
    if not ok:
        raise SliceSpecError(f"{field} must be a canonical UUID v4.")


def _int(value: object, minimum: int) -> bool:
    return type(value) is int and value >= minimum


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def brief_path(cycle: int, slice_id: str) -> str:
    """Return the task-relative path of a thought slice's brief."""
    return f"cycles/{cycle}/slices/{slice_id}/brief.md"


def _attachment_inputs(attachments: Sequence[Mapping[str, str]]) -> list[dict[str, str]]:
    return [
        {"path": item["path"], "role": "attachment", "label": f"添付「{item['name']}」"}
        for item in attachments
    ]


def root_research_spec(
    *, task_id: str, slice_id: str, question: str, attachments: Sequence[Mapping[str, str]],
    cycle: int = 1, spec_version: int = 1,
) -> dict[str, object]:
    """Return the validated spec of the research root (the 2A path)."""
    inputs = _attachment_inputs(attachments)
    return _slice_spec(
        task_id, cycle, slice_id, "research", None, question, inputs, RESEARCH_COMPLETION, spec_version)


def root_thought_spec(
    *, task_id: str, slice_id: str, question: str, attachments: Sequence[Mapping[str, str]],
    cycle: int = 1, spec_version: int = 1, material: Sequence[Mapping[str, str]] = (),
) -> dict[str, object]:
    """Return the validated spec of the thought root: brief, every attachment, then given material."""
    inputs = _attachment_inputs(attachments)
    inputs += [{"path": m["path"], "role": "material", "label": m["label"]} for m in material]
    brief = {"path": brief_path(cycle, slice_id), "role": "brief", "label": BRIEF_LABEL}
    return _slice_spec(
        task_id, cycle, slice_id, "thought", None, question, [brief, *inputs], THOUGHT_COMPLETION, spec_version)


def _slice_spec(task_id, cycle, slice_id, kind, parent, question, inputs, completion, spec_version):
    paths = [item["path"] for item in inputs if item["role"] != "brief"]
    thought = kind == "thought"
    kinds = list(CHILD_KINDS if paths else ("thought",))
    if spec_version == 2:
        kinds.append("acquire")
    return validate_spec({
        "spec_version": spec_version, "task_id": task_id, "cycle": cycle, "slice_id": slice_id,
        "kind": kind, "parent_slice_id": parent, "question": question, "inputs": inputs,
        "outputs": list(THOUGHT_OUTPUTS if thought else RESEARCH_OUTPUTS),
        "allowed_actions": list(ACTIONS) if thought else [],
        "allowed_child_kinds": kinds if thought else [],
        "child_inputs": paths, "completion": list(completion),
    })


def child_spec(next_child, *, task_id: str, cycle: int, spec_version: int = 1) -> dict:
    """Build the first spec from an accepted next.json child."""
    inputs = []
    if next_child["kind"] == "thought":
        inputs.append({"path": brief_path(cycle, next_child["slice_id"]),
                       "role": "brief", "label": BRIEF_LABEL})
    for path in next_child["inputs"]:
        role = "attachment" if path.startswith("attachments/") else "material"
        inputs.append({"path": path, "role": role, "label": path.rsplit("/", 1)[-1]})
    return _slice_spec(task_id, cycle, next_child["slice_id"], next_child["kind"],
                       next_child["parent_slice_id"], next_child["question"], inputs,
                       [next_child["expected_output"], next_child["completion_criteria"]], spec_version)


def resume_spec(node, inputs, *, task_id: str, cycle: int, slice_id: str, spec_version: int = 1) -> dict:
    """Build a thought spec with the ordered inputs selected for this round."""
    if node["kind"] != "thought":
        raise SliceSpecError("Only a thought node can resume.")
    return _slice_spec(task_id, cycle, slice_id, "thought", node["parent_slice_id"],
                       node["question"], [dict(item) for item in inputs], node["completion"], spec_version)


def _validate_path(path: object, cycle: int, version: int, role: object) -> None:
    if (
        not isinstance(path, str) or not path or len(path) > 512 or path.startswith("/")
        or "\\" in path or "\x00" in path
        or any(part in ("", ".", "..") for part in path.split("/"))
    ):
        raise SliceSpecError(f"Input path must be a relative POSIX path: {path!r}")
    if version == 2 and path.startswith(f"cycles/{cycle}/fetches/"):
        parts = path.split("/")
        if len(parts) != 5 or parts[4] != "result.md" or role not in ("material", "child_result"):
            raise SliceSpecError("A fetch input must reference a result.md as material or child_result.")
        _uuid4(parts[3], "fetch ID")
        return
    if not path.startswith(("attachments/", f"cycles/{cycle}/slices/")):
        raise SliceSpecError(f"Input path has an unsupported prefix: {path!r}")


def _validate_inputs(spec: Mapping[str, object], kind: str) -> list[str]:
    inputs, cycle = spec["inputs"], spec["cycle"]
    if not isinstance(inputs, list) or not 1 <= len(inputs) <= 50:
        raise SliceSpecError("inputs must hold 1 to 50 entries.")
    paths = []
    for position, item in enumerate(inputs):
        if not isinstance(item, dict) or set(item) != {"path", "role", "label"}:
            raise SliceSpecError("Each input needs exactly path, role and label.")
        _validate_path(item["path"], cycle, spec["spec_version"], item["role"])
        if item["role"] not in ROLES:
            raise SliceSpecError(f"Unknown input role: {item['role']!r}")
        if not _text(item["label"]):
            raise SliceSpecError("Input label must be non-empty text.")
        if (item["role"] == "brief") != (kind == "thought" and position == 0):
            raise SliceSpecError("Only the first input of a thought slice may be the brief.")
        paths.append(item["path"])
    if len(set(paths)) != len(paths):
        raise SliceSpecError("Input paths must be unique.")
    return paths


def _validate_list(value: object, field: str, allowed: Sequence[str], *, nonempty: bool) -> list[str]:
    ordered = [item for item in allowed if isinstance(value, list) and item in value]
    if value != ordered or (nonempty and not value):
        raise SliceSpecError(f"{field} must be {'a non-empty ' if nonempty else 'an '}ordered subset of {list(allowed)}.")
    return ordered


def validate_spec(spec: object) -> dict[str, object]:
    """Return the spec unchanged when valid; raise SliceSpecError otherwise."""
    if not isinstance(spec, dict) or set(spec) != SPEC_KEYS:
        raise SliceSpecError("Spec keys must match the contract exactly.")
    if type(spec["spec_version"]) is not int or spec["spec_version"] not in (1, 2):
        raise SliceSpecError("spec_version must be the integer 1 or 2.")
    _uuid4(spec["task_id"], "task_id")
    _uuid4(spec["slice_id"], "slice_id")
    if not _int(spec["cycle"], 1):
        raise SliceSpecError("cycle must be a positive integer.")
    kind = spec["kind"]
    if kind not in ("research", "thought"):
        raise SliceSpecError("kind must be research or thought.")
    if spec["parent_slice_id"] is not None:
        _uuid4(spec["parent_slice_id"], "parent_slice_id")
    question = spec["question"]
    if not _text(question) or (kind == "research" and len(question) > 2000):
        raise SliceSpecError("question must be non-empty text (research: at most 2000 characters).")
    _validate_inputs(spec, kind)
    expected_outputs = RESEARCH_OUTPUTS if kind == "research" else THOUGHT_OUTPUTS
    if spec["outputs"] != expected_outputs:
        raise SliceSpecError(f"outputs must be {expected_outputs} for {kind}.")
    if kind == "research":
        if spec["allowed_actions"] != [] or spec["allowed_child_kinds"] != []:
            raise SliceSpecError("A research slice has no actions or child kinds.")
    else:
        _validate_list(spec["allowed_actions"], "allowed_actions", ACTIONS, nonempty=True)
        kinds = (*CHILD_KINDS, "acquire") if spec["spec_version"] == 2 else CHILD_KINDS
        _validate_list(spec["allowed_child_kinds"], "allowed_child_kinds", kinds, nonempty=False)
    expected = [item["path"] for item in spec["inputs"] if item["role"] != "brief"]
    if spec["child_inputs"] != expected:
        raise SliceSpecError("child_inputs must equal the inputs without the brief, in order.")
    if kind == "thought" and not expected and "research" in spec["allowed_child_kinds"]:
        raise SliceSpecError("A research child needs at least one input.")
    completion = spec["completion"]
    if (
        not isinstance(completion, list) or not 1 <= len(completion) <= 10
        or not all(_text(item) and len(item) <= 500 for item in completion)
    ):
        raise SliceSpecError("completion must hold 1 to 10 texts of at most 500 characters.")
    return spec

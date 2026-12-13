"""Decode and validate decision_json v1 and v2. Entries: parse_decision, DecisionError.

Standard library only. Failures carry the contract's reason code; the first failure wins.
"""

from collections.abc import Mapping
import json
import re
import unicodedata

from .sources import SourceRequestError, resolve_request

MAX_TEXT = 20000
_BASE_KEYS = {"decision_version", "action", "title", "reasoning", "evidence", "open_questions"}
_ACTION_KEYS = {
    "spawn": {"children"}, "answer": {"answer"}, "stop": {"stop_reason"},
}
_CHILD_KEYS = {"key", "kind", "question", "expected_output", "completion_criteria", "inputs"}
_KEY = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


class DecisionError(ValueError):
    """A decision_json failed validation; code is the contract's reason code."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _schema(message: str) -> DecisionError:
    return DecisionError("decision_schema_invalid", message)


def _decode(text: object) -> object:
    if isinstance(text, str) and len(text) > MAX_TEXT:
        raise DecisionError("decision_too_large", f"The decision exceeds {MAX_TEXT} characters.")
    duplicated = []

    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        if len({key for key, _ in items}) != len(items):
            duplicated.append(True)
        return dict(items)

    def constant(name: str) -> object:
        raise ValueError(f"Non-finite number {name}.")

    try:
        if not isinstance(text, str):
            raise TypeError("The decision is not a string.")
        value = json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
    except (TypeError, ValueError, RecursionError) as exc:
        raise DecisionError("decision_not_json", f"Not strict JSON: {exc}") from None
    if duplicated:
        raise DecisionError("decision_duplicate_key", "An object repeats a key.")
    return value


def _string(value: object, field: str, maximum: int, *, line: bool = False) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise _schema(f"{field} must be non-empty text of at most {maximum} characters.")
    if line and any(char in "\u2028\u2029" or unicodedata.category(char).startswith("C") for char in value):
        raise _schema(f"{field} must not contain line breaks or control characters.")
    return value


def _list(value: object, field: str, minimum: int, maximum: int) -> list[object]:
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise _schema(f"{field} must hold {minimum} to {maximum} entries.")
    return value


def _exact(value: object, keys: set[str], field: str) -> dict[str, object]:
    if not isinstance(value, dict) or set(value) != keys:
        raise _schema(f"{field} must have exactly the keys {sorted(keys)}.")
    return value


def _check_claims(claims: object) -> None:
    statements = set()
    for claim in _list(claims, "claims", 1, 30):
        _exact(claim, {"statement", "basis", "sources"}, "A claim")
        statement = _string(claim["statement"], "statement", 500).strip()
        if statement in statements:
            raise _schema("Claim statements must be unique.")
        statements.add(statement)
        if claim["basis"] not in ("fact", "inference"):
            raise _schema("Claim basis must be fact or inference.")
        sources = _list(claim["sources"], "sources", int(claim["basis"] == "fact"), 10)
        if not all(isinstance(path, str) for path in sources) or len(set(sources)) != len(sources):
            raise _schema("Claim sources must be distinct strings.")


def _check_schema(data: dict[str, object]) -> dict[str, object]:
    action = data.get("action")
    if not isinstance(action, str) or action not in _ACTION_KEYS:
        raise _schema("action must be spawn, answer or stop.")
    v2 = data["decision_version"] == 2
    keys = _BASE_KEYS | _ACTION_KEYS[action]
    if v2 and action == "answer":
        keys.add("claims")
    _exact(data, keys, "The decision")
    _string(data["title"], "title", 120, line=True)
    _string(data["reasoning"], "reasoning", 4000)
    evidence = _list(data["evidence"], "evidence", 1 if action == "answer" else 0, 20)
    for item in evidence:
        _exact(item, {"source", "note"}, "An evidence entry")
        _string(item["source"], "source", 512)
        _string(item["note"], "note", 500)
    for item in _list(data["open_questions"], "open_questions", 0, 20):
        _string(item, "open_questions entry", 500)
    if action == "answer":
        _string(data["answer"], "answer", 8000)
        if v2:
            _check_claims(data["claims"])
    elif action == "stop":
        _string(data["stop_reason"], "stop_reason", 2000)
    else:
        for child in _list(data["children"], "children", 1, 10):
            acquire = v2 and isinstance(child, dict) and child.get("kind") == "acquire"
            _exact(child, _CHILD_KEYS | {"request"} if acquire else _CHILD_KEYS, "A child")
            if not isinstance(child["key"], str) or not _KEY.fullmatch(child["key"]):
                raise _schema("A child key must match [a-z0-9][a-z0-9-]{0,31}.")
            if not isinstance(child["kind"], str):
                raise _schema("A child kind must be a string.")
            _string(child["question"], "A child question", 1000)
            _string(child["expected_output"], "expected_output", 500)
            _string(child["completion_criteria"], "completion_criteria", 500)
            paths = _list(child["inputs"], "A child's inputs", 0, 49)
            if not all(isinstance(path, str) and path for path in paths) or len(set(paths)) != len(paths):
                raise _schema("A child's inputs must be unique, non-empty strings.")
    return data


def _check_children(data: dict[str, object], spec: Mapping[str, object]) -> None:
    keys, questions = set(), set()
    for child in data["children"]:
        if child["kind"] not in spec["allowed_child_kinds"]:
            raise DecisionError("decision_child_invalid", f"Child kind not allowed: {child['kind']!r}")
        if child["key"] in keys or child["question"].strip() in questions:
            raise DecisionError("decision_child_invalid", "Child keys and questions must be unique.")
        keys.add(child["key"])
        questions.add(child["question"].strip())
        if child["kind"] == "acquire" and child["inputs"]:
            raise DecisionError("decision_child_invalid", "An acquire child must have empty inputs.")
        if child["kind"] == "research" and not child["inputs"]:
            raise DecisionError("decision_child_invalid", "A research child needs at least one input.")


def _translate(path: str, allowed: set[str], visible: Mapping[str, str]) -> str:
    if path not in allowed:
        raise DecisionError("decision_reference_out_of_scope", f"Path is not an allowed input: {path!r}")
    return visible[path]


def parse_decision(
    text: object, spec: Mapping[str, object], visible_paths: Mapping[str, str], *, catalog: dict | None = None,
) -> dict[str, object]:
    """Validate decision text; visible_paths maps Gleaner paths to task paths.

    Returns the decision with every referenced path converted to its task path.
    """
    expected_version = spec.get("spec_version", 1)
    if expected_version == 2 and catalog is None:
        raise ValueError("A v2 spec requires a catalog.")
    data = _decode(text)
    if not isinstance(data, dict):
        raise DecisionError("decision_not_object", "The top level must be a JSON object.")
    version = data.get("decision_version")
    if type(version) is not int or version not in (1, 2) or version != expected_version:
        raise DecisionError("decision_version_unsupported", f"decision_version must be the integer {expected_version}.")
    _check_schema(data)
    if data["action"] not in spec["allowed_actions"]:
        raise DecisionError("decision_action_not_allowed", f"Action not allowed: {data['action']!r}")
    if data["action"] == "spawn":
        _check_children(data, spec)
        for child in data["children"]:
            if version == 2 and child["kind"] == "acquire":
                try:
                    child["request"] = resolve_request(child["request"], catalog)
                except SourceRequestError as exc:
                    raise DecisionError("decision_request_invalid", str(exc)) from exc
    inputs = {item["path"] for item in spec["inputs"]}
    evidence_ok = {g for g, t in visible_paths.items() if t in inputs}
    child_ok = {g for g, t in visible_paths.items() if t in set(spec["child_inputs"])}
    result = {**data, "evidence": [
        {**item, "source": _translate(item["source"], evidence_ok, visible_paths)}
        for item in data["evidence"]
    ]}
    if data["action"] == "spawn":
        result["children"] = [
            {**child, "inputs": [_translate(p, child_ok, visible_paths) for p in child["inputs"]]}
            for child in data["children"]
        ]
    if version == 2 and data["action"] == "answer":
        cited = {item["source"] for item in data["evidence"]}
        result["claims"] = [
            {**claim, "sources": [_translate(path, cited, visible_paths) for path in claim["sources"]]}
            for claim in data["claims"]
        ]
    return result

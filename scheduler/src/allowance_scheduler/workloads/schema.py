"""A small JSON-schema validator supporting exactly the keywords workload profiles use (stdlib only).
Public: check_schema, validate_json. Imports workloads, core types, interfaces and epoch; never ops, codex or sim.
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping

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

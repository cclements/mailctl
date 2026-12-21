"""JSON Schema helpers for tool arguments and the result envelope."""

from __future__ import annotations

import re
from typing import Any

from .jsonrpc import INVALID_PARAMS, JsonRpcError

TOOL_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["tool", "exitCode", "succeeded", "result", "stdout", "stderr", "durationSeconds", "truncated"],
    "properties": {
        "tool": {"type": "string"},
        "exitCode": {"type": "integer"},
        "succeeded": {"type": "boolean"},
        "result": {},
        "stdout": {"type": "string"},
        "stderr": {"type": "string"},
        "durationSeconds": {"type": "number"},
        "truncated": {"type": "boolean"},
    },
}


def object_schema(properties: dict[str, Any], *, required: list[str] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = required
    return schema


def string_prop(
    description: str,
    *,
    max_length: int | None = None,
    enum: list[str] | None = None,
    pattern: str | None = None,
) -> dict[str, Any]:
    """A string argument. `pattern` must match the whole value: write it anchored, ^...$."""
    prop: dict[str, Any] = {"type": "string", "description": description}
    if max_length is not None:
        prop["maxLength"] = max_length
    if enum is not None:
        prop["enum"] = enum
    if pattern is not None:
        prop["pattern"] = pattern
    return prop


# A message reference: the numeric id a list returns, as a JSON number or a
# string, or a mid:/gid:/conv: reference. It never starts with "-", so no id
# can be read as an option when it reaches the command line.
MESSAGE_ID_PATTERN = r"^[^-][\s\S]*$"


def message_id_prop(description: str) -> dict[str, Any]:
    return {
        "type": ["integer", "string"],
        "description": description,
        "minimum": 0,
        "maximum": 2**63 - 1,
        "maxLength": 1024,
        "pattern": MESSAGE_ID_PATTERN,
    }


def integer_prop(
    description: str, *, minimum: int | None = None, maximum: int | None = None
) -> dict[str, Any]:
    prop: dict[str, Any] = {"type": "integer", "description": description}
    if minimum is not None:
        prop["minimum"] = minimum
    if maximum is not None:
        prop["maximum"] = maximum
    return prop


def object_prop(
    description: str,
    properties: dict[str, Any] | None = None,
    *,
    values: dict[str, Any] | None = None,
    max_properties: int | None = None,
) -> dict[str, Any]:
    """An object argument: named `properties`, or free keys whose values match `values`."""
    prop: dict[str, Any] = {"type": "object", "description": description}
    if properties is not None:
        prop["properties"] = properties
    prop["additionalProperties"] = values if values is not None else False
    if max_properties is not None:
        prop["maxProperties"] = max_properties
    return prop


def boolean_prop(description: str) -> dict[str, Any]:
    return {"type": "boolean", "description": description}


def array_prop(
    description: str,
    *,
    items: dict[str, Any] | None = None,
    min_items: int | None = None,
    max_items: int | None = None,
) -> dict[str, Any]:
    prop: dict[str, Any] = {"type": "array", "description": description, "items": items or {"type": "string"}}
    if min_items is not None:
        prop["minItems"] = min_items
    if max_items is not None:
        prop["maxItems"] = max_items
    return prop


def validate_arguments(schema: dict[str, Any], arguments: Any) -> dict[str, Any]:
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise JsonRpcError(INVALID_PARAMS, "Tool arguments must be an object")
    properties = schema.get("properties") or {}
    for name in schema.get("required") or []:
        if name not in arguments:
            raise JsonRpcError(INVALID_PARAMS, f"Missing required argument: {name}")
    unknown = [key for key in arguments if key not in properties]
    if unknown:
        raise JsonRpcError(
            INVALID_PARAMS,
            f"Unknown argument: {unknown[0]}. Allowed: {', '.join(properties) or 'none'}",
        )
    return {name: _validate_value(name, properties[name], value) for name, value in arguments.items()}


def _validate_value(name: str, spec: dict[str, Any], value: Any) -> Any:
    if "anyOf" in spec:
        # An object is checked against the form whose required keys it has,
        # and otherwise against the first, so the error names one form's rule.
        forms = spec["anyOf"]
        keys = set(value) if isinstance(value, dict) else set()
        chosen = next((form for form in forms if form.get("required") and keys >= set(form["required"])), forms[0])
        return _validate_value(name, chosen, value)
    expected = spec.get("type")
    if isinstance(expected, list):
        # Only ["integer", "string"] is used: a message id. The value keeps
        # its JSON type; the tool turns either into the command's argument.
        if "integer" in expected and isinstance(value, int) and not isinstance(value, bool):
            return _validate_value(name, {**spec, "type": "integer"}, value)
        if "string" in expected and isinstance(value, str):
            return _validate_value(name, {**spec, "type": "string"}, value)
        raise JsonRpcError(INVALID_PARAMS, f"Argument {name} must be {' or '.join(expected)}")
    if expected == "string":
        if not isinstance(value, str):
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} must be a string")
        if "\x00" in value:
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} must not contain NUL bytes")
        max_length = spec.get("maxLength")
        if isinstance(max_length, int) and len(value) > max_length:
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} is longer than {max_length} characters")
        if len(value) < spec.get("minLength", 0):
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} is empty")
        enum = spec.get("enum")
        if isinstance(enum, list) and value not in enum:
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} must be one of: {', '.join(enum)}")
        pattern = spec.get("pattern")
        if isinstance(pattern, str) and not re.fullmatch(pattern, value):
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} does not match {pattern}")
        return value
    if expected == "integer":
        coerced = _coerce_integer(value)
        if coerced is None:
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} must be an integer")
        _check_bounds(name, spec, coerced)
        return coerced
    if expected == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} must be a number")
        _check_bounds(name, spec, value)
        return value
    if expected == "boolean":
        coerced = _coerce_boolean(value)
        if coerced is None:
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} must be true or false")
        return coerced
    if expected == "object":
        if not isinstance(value, dict):
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} must be an object")
        known = spec.get("properties") or {}
        extra = spec.get("additionalProperties", True)
        checked: dict[str, Any] = {}
        for key, item in value.items():
            if key in known:
                checked[key] = _validate_value(f"{name}.{key}", known[key], item)
            elif isinstance(extra, dict):
                checked[key] = _validate_value(f"{name}.{key}", extra, item)
            elif extra is False:
                raise JsonRpcError(INVALID_PARAMS, f"Argument {name} does not take {key}")
            else:
                checked[key] = item
        max_properties = spec.get("maxProperties")
        if isinstance(max_properties, int) and len(value) > max_properties:
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} allows at most {max_properties} entries")
        for key in spec.get("required") or []:
            if key not in value:
                raise JsonRpcError(INVALID_PARAMS, f"Argument {name} needs {key}")
        return checked
    if expected == "array":
        if not isinstance(value, list):
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} must be an array")
        max_items = spec.get("maxItems")
        if isinstance(max_items, int) and len(value) > max_items:
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} allows at most {max_items} items")
        min_items = spec.get("minItems")
        if isinstance(min_items, int) and len(value) < min_items:
            raise JsonRpcError(INVALID_PARAMS, f"Argument {name} needs at least {min_items} items")
        item_spec = spec.get("items")
        if isinstance(item_spec, dict) and item_spec:
            return [_validate_value(f"{name}[{index}]", item_spec, item) for index, item in enumerate(value)]
        return value
    return value


def _coerce_integer(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"-?\d{1,18}", value.strip()):
        return int(value.strip())
    return None


def _coerce_boolean(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "yes", "1", "on"}:
            return True
        if lowered in {"false", "no", "0", "off"}:
            return False
    return None


def _check_bounds(name: str, spec: dict[str, Any], value: int | float) -> None:
    minimum = spec.get("minimum")
    maximum = spec.get("maximum")
    if isinstance(minimum, (int, float)) and value < minimum:
        raise JsonRpcError(INVALID_PARAMS, f"{name} must be at least {minimum}")
    if isinstance(maximum, (int, float)) and value > maximum:
        raise JsonRpcError(INVALID_PARAMS, f"{name} must be at most {maximum}")

"""Bound structured outputs before model dispatch, then validate provider results."""

import json
import re

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError

from agentic.evidence import strict_json_loads

MAX_SCHEMA_BYTES = 16_384
MAX_SCHEMA_NODES = 2048
MAX_SCHEMA_DEPTH = 32
MAX_SCHEMA_EXPANSION = 8192
SCHEMA_ERROR = "Invalid or oversized structured response schema"


def _schema_text_bytes(value: str) -> int:
    if len(value) > MAX_SCHEMA_BYTES:
        raise ValueError(SCHEMA_ERROR)
    try:
        return len(value.encode("utf-8"))
    except UnicodeError:
        raise ValueError(SCHEMA_ERROR) from None


def _record_reference(value, error, references, path):
    reference = value["$ref"]
    if not isinstance(reference, str):
        raise ValueError(error)
    _schema_text_bytes(reference)
    if not reference.startswith("#/") or "%" in reference or re.search(r"~(?![01])", reference):
        raise ValueError(error)
    target = tuple(part.replace("~1", "/").replace("~0", "~") for part in reference[2:].split("/"))
    references.append((path, target))


def _visit_properties(value, children, path, pending, depth, references):
    error = SCHEMA_ERROR
    text_bytes = 0
    if len(value) > MAX_SCHEMA_NODES or any(type(key) is not str for key in value):
        raise ValueError(error)
    if set(value) & {"$id", "$schema", "$dynamicRef", "$dynamicAnchor", "$recursiveRef", "$recursiveAnchor"}:
        raise ValueError(error)
    for key, child in value.items():
        text_bytes += _schema_text_bytes(key)
        children.append((*path, key))
        pending.append((child, children[-1], depth + 1))
    if "$ref" in value:
        _record_reference(value, error, references, path)
    return text_bytes


def _validate_expansion(references, nodes, error, edges):
    for source, target in references:
        if target not in nodes or type(nodes[target]) not in (dict, bool):
            raise ValueError(error)
        edges[source].append(target)
    visiting, sizes, depths = set(), {}, {}

    def bound_expansion(path, depth=0):
        if path in visiting or depth > MAX_SCHEMA_DEPTH:
            raise ValueError(error)
        if path in sizes:
            return sizes[path], depths[path]
        visiting.add(path)
        size, longest = 1, 0
        for child in edges[path]:
            child_size, child_depth = bound_expansion(child, depth + 1)
            size += child_size
            longest = max(longest, child_depth + 1)
            if size > MAX_SCHEMA_EXPANSION or longest > MAX_SCHEMA_DEPTH:
                raise ValueError(error)
        visiting.remove(path)
        sizes[path], depths[path] = size, longest
        return size, longest

    bound_expansion(())


def _scalar_bytes(value) -> int:
    if type(value) is str:
        return _schema_text_bytes(value)
    if value is None or type(value) in (bool, int, float):
        try:
            return len(json.dumps(value, allow_nan=False))
        except ValueError:
            raise ValueError(SCHEMA_ERROR) from None
    raise ValueError(SCHEMA_ERROR)


def _check_schema_graph(response_schema: dict) -> None:
    """Bound the raw input and its expansion through local references."""
    error = SCHEMA_ERROR
    pending = [(response_schema, (), 0)]
    nodes, edges, references = {}, {}, []
    text_bytes = 0
    while pending:
        value, path, depth = pending.pop()
        if len(nodes) >= MAX_SCHEMA_NODES or depth > MAX_SCHEMA_DEPTH:
            raise ValueError(error)
        nodes[path] = value
        children = []
        if type(value) is dict:
            text_bytes += _visit_properties(value, children, path, pending, depth, references)
        elif type(value) is list:
            if len(value) > MAX_SCHEMA_NODES:
                raise ValueError(error)
            for index, child in enumerate(value):
                children.append((*path, str(index)))
                pending.append((child, children[-1], depth + 1))
        else:
            text_bytes += _scalar_bytes(value)
        if text_bytes > MAX_SCHEMA_BYTES:
            raise ValueError(error)
        edges[path] = children
    _validate_expansion(references, nodes, error, edges)


def response_format(response_schema: dict | None) -> dict | None:
    """Snapshot a bounded application-owned schema without resolving remote resources."""
    if response_schema is None:
        return None
    error = SCHEMA_ERROR
    if type(response_schema) is not dict or response_schema.get("type") != "object":
        raise ValueError(error)
    _check_schema_graph(response_schema)
    encoded = json.dumps(response_schema, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(encoded.encode("utf-8")) > MAX_SCHEMA_BYTES:
        raise ValueError(error)
    schema = json.loads(encoded)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        raise ValueError(error) from None
    return {
        "type": "json_schema",
        "json_schema": {"name": "agentic_response", "strict": True, "schema": schema},
    }


def format_units(format_spec: dict | None) -> int:
    if format_spec is None:
        return 0
    return len(
        json.dumps(
            {"response_format": format_spec}, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    )


def validate_structured_text(text: str, format_spec: dict) -> None:
    try:
        parsed = strict_json_loads(text)
        Draft202012Validator(format_spec["json_schema"]["schema"]).validate(parsed)
    except (ValueError, ValidationError, RecursionError):
        raise ValueError("Model returned invalid structured output") from None

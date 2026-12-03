"""Typed entity schemas.

A kind with a JSON file in `app/schemas/` is validated on write. A kind without
one stays free-form, so ad-hoc records keep working.
"""

import json
from pathlib import Path

from . import db

SCHEMA_DIR = Path(__file__).resolve().parent / "schemas"

_TYPES = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "object": dict,
    "array": list,
}

_cache: dict[str, dict] | None = None


def schemas() -> dict[str, dict]:
    global _cache
    if _cache is None:
        _cache = {}
        if SCHEMA_DIR.is_dir():
            for path in sorted(SCHEMA_DIR.glob("*.json")):
                _cache[path.stem] = json.loads(path.read_text())
    return _cache


def kinds() -> list[str]:
    return sorted(schemas())


def describe(kind: str) -> str:
    schema = schemas().get(kind)
    if not schema:
        return (f"{kind} has no schema, so any fields are accepted. "
                f"Kinds with schemas: {', '.join(kinds()) or 'none'}")
    lines = [f"{kind}: {schema.get('description', '')}"]
    for name, spec in (schema.get("fields") or {}).items():
        flag = "required" if spec.get("required") else "optional"
        extra = f", one of {spec['enum']}" if spec.get("enum") else ""
        lines.append(f"  - {name}: {spec.get('type', 'any')} ({flag}{extra})")
    return "\n".join(lines)


def validate(kind: str, data: dict, partial: bool = False) -> str | None:
    """Return an error message, or None when the data is valid."""
    schema = schemas().get(kind)
    if not schema:
        return None
    fields: dict = schema.get("fields") or {}

    if not partial:
        for name, spec in fields.items():
            if spec.get("required") and name not in data:
                return f"missing required field '{name}' for {kind}"

    for name, value in data.items():
        spec = fields.get(name)
        if spec is None:
            if schema.get("strict"):
                return f"unknown field '{name}' for {kind}"
            continue
        expected = spec.get("type")
        py_type = _TYPES.get(expected)
        if py_type and not isinstance(value, py_type):
            return f"field '{name}' must be {expected}"
        if expected in ("integer", "number") and isinstance(value, bool):
            return f"field '{name}' must be {expected}"
        if "enum" in spec and value not in spec["enum"]:
            return f"field '{name}' must be one of {spec['enum']}"
    return None


def create(kind: str, data: dict) -> dict:
    error = validate(kind, data)
    if error:
        raise ValueError(error)
    return db.entity_create(kind, data)


def update(eid: str, data: dict) -> dict | None:
    existing = db.entity_get(eid)
    if not existing:
        return None
    error = validate(existing["kind"], data, partial=True)
    if error:
        raise ValueError(error)
    return db.entity_update(eid, data)

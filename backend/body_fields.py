"""Type checks for fields of free-form JSON request bodies (``payload: dict = Body(...)``).

FastAPI only checks that such a body is an object; a field of the wrong type used to reach code that calls ``.get``
on a string or hashes a list, and the request failed with a 500. These helpers check a field at the endpoint boundary
and answer 422 with the field name and the expected type, the same status FastAPI uses for its own validation.
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import HTTPException

_MISSING = object()


def _invalid(name: str, expected: str, value: Any) -> HTTPException:
    return HTTPException(
        status_code=422,
        detail={"field": name, "message": f"'{name}' must be {expected}, not {type(value).__name__}"},
    )


def mapping_field(payload: dict, name: str, *, required: bool = False) -> Optional[dict]:
    """The object at ``payload[name]``; None when absent or null (unless required)."""
    value = payload.get(name, _MISSING)
    if value is _MISSING or value is None:
        if required:
            raise HTTPException(status_code=422, detail={"field": name, "message": f"'{name}' is required"})
        return None
    if not isinstance(value, dict):
        raise _invalid(name, "an object", value)
    return value


def string_field(payload: dict, name: str, *, required: bool = True) -> Optional[str]:
    """The string at ``payload[name]``; absent or null is a 422 when required, else None."""
    value = payload.get(name, _MISSING)
    if value is _MISSING or value is None:
        if required:
            raise HTTPException(status_code=422, detail={"field": name, "message": f"'{name}' is required"})
        return None
    if not isinstance(value, str):
        raise _invalid(name, "a string", value)
    return value

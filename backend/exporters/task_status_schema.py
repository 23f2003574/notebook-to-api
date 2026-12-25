"""The JSON Schema of GET /tasks/{task_id}'s 200 body, shared by the compile-time contract (static_openapi) and the
generated app, so both describe a background task's status identically, including its `progress`."""
from __future__ import annotations

TASK_PROGRESS_SCHEMA = {
    "type": "object",
    "description": "How far the task is, as notebook_progress(fraction, message) reported it; set once the task reports "
                   "progress and always when it completes successfully (fraction 1.0).",
    "properties": {
        "fraction": {"type": "number", "minimum": 0, "maximum": 1},
        "message": {"type": ["string", "null"]},
        "updated_at": {"type": "number", "description": "Unix time of the report."},
    },
    "required": ["fraction", "message", "updated_at"],
}

TASK_STATUS_SCHEMA = {
    "type": "object",
    "description": "A background task: its status, timestamps, progress and, once finished, its result or error.",
    "properties": {
        "status": {"type": "string", "enum": ["pending", "processing", "completed", "failed", "cancelled"]},
        "endpoint": {"type": "string"},
        "request_id": {"type": "string"},
        "created_at": {"type": "number"},
        "started_at": {"type": "number"},
        "finished_at": {"type": "number"},
        "expires_at": {"type": "number", "description": "When a finished task is deleted."},
        "callback_url": {"type": ["string", "null"]},
        "retried_from": {"type": "string"},
        "progress": TASK_PROGRESS_SCHEMA,
        "result": {"description": "The endpoint's result, once completed."},
        "error": {"type": "string"},
        "error_type": {"type": "string"},
    },
    "required": ["status", "created_at"],
}

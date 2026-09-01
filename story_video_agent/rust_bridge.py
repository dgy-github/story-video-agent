"""Payload builders matching the main project's Rust media capability contracts."""
from __future__ import annotations
from typing import Any

GATEWAY_TASK_STATUSES = frozenset({"queued", "running", "succeeded", "failed", "cancelled"})
_GATEWAY_TASK_STATUS_FIELDS = frozenset({"schema", "status", "result", "error"})


def append_generation_request(request: dict[str, Any]) -> dict[str, Any]:
    if request.get("schema") != "video-generation-request/v1":
        raise ValueError("video generation request v1 required")
    if not request.get("project_id") or not request.get("request_id"):
        raise ValueError("project_id and request_id required")
    return {"schema": "media-project-capability-request/v1",
            "operation": "append_generation_request", "record": dict(request)}

def normalize_gateway_task_status(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("gateway status payload must be an object")
    if payload.get("schema") != "media-gateway-task-status/v1":
        raise ValueError("unexpected gateway status schema")
    if payload.keys() - _GATEWAY_TASK_STATUS_FIELDS:
        raise ValueError("unexpected gateway task status field")
    status = payload.get("status")
    if not isinstance(status, str) or status not in GATEWAY_TASK_STATUSES:
        raise ValueError("unknown gateway task status")
    if "result" in payload and not isinstance(payload["result"], dict):
        raise ValueError("gateway task result must be an object")
    if status == "succeeded" and "result" not in payload:
        raise ValueError("successful gateway task requires result")
    if "error" in payload and (not isinstance(payload["error"], str) or not payload["error"]):
        raise ValueError("gateway task error must be a non-empty string")
    return dict(payload)

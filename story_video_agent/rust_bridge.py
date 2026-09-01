"""Payload builders matching the main project's Rust media capability contracts."""
from __future__ import annotations
from typing import Any

def append_generation_request(request: dict[str, Any]) -> dict[str, Any]:
    if request.get("schema") != "video-generation-request/v1":
        raise ValueError("video generation request v1 required")
    if not request.get("project_id") or not request.get("request_id"):
        raise ValueError("project_id and request_id required")
    return {"schema": "media-project-capability-request/v1",
            "operation": "append_generation_request", "record": dict(request)}

def normalize_gateway_task_status(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("schema") != "media-gateway-task-status/v1":
        raise ValueError("unexpected gateway status schema")
    status = payload.get("status")
    if status not in {"queued", "running", "succeeded", "failed", "cancelled"}:
        raise ValueError("unknown gateway task status")
    if status == "succeeded" and not isinstance(payload.get("result"), dict):
        raise ValueError("successful gateway task requires result")
    return dict(payload)

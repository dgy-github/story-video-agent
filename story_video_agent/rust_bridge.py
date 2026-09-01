"""Payload builders matching the main project's Rust media capability contracts."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from .control_plan import (
    RUST_VIDEO_REQUEST_FIELDS,
    build_control_plan,
    normalize_rust_video_request,
    required_control_schemas,
    validate_control_plan,
)

GATEWAY_TASK_STATUSES = frozenset({"queued", "running", "succeeded", "failed", "cancelled"})
_GATEWAY_TASK_STATUS_FIELDS = frozenset({"schema", "status", "result", "error"})
_CONTROL_FIELDS = frozenset({"scene_control_bundle", "action_control_bundle"})
CONTROL_PLAN_CAPABILITY = "video-generation-control-plan/v1"
_PREPARATION_FIELDS = frozenset(
    {
        "schema",
        "state",
        "request",
        "control_plan",
        "reason",
        "required_controls",
        "missing_capabilities",
    }
)


def _split_request_controls(request: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """Normalize the closed v1 request while keeping companion controls apart."""

    if not isinstance(request, dict):
        raise ValueError("Rust video request must be an object")
    if set(request) - RUST_VIDEO_REQUEST_FIELDS - _CONTROL_FIELDS:
        raise ValueError("Rust video request has unexpected fields")
    normalized = normalize_rust_video_request(
        {field: request[field] for field in RUST_VIDEO_REQUEST_FIELDS if field in request}
    )
    return normalized, {field: request[field] for field in _CONTROL_FIELDS if field in request}


def _normalize_runtime_capabilities(runtime_capabilities: Any) -> frozenset[str]:
    """Accept an iterable of non-blank capability identifiers."""

    if isinstance(runtime_capabilities, (str, bytes)) or not isinstance(runtime_capabilities, Iterable):
        raise ValueError("runtime_capabilities must be an iterable of strings")
    normalized = set()
    for capability in runtime_capabilities:
        if not isinstance(capability, str) or not capability.strip():
            raise ValueError("runtime capabilities must be non-blank strings")
        normalized.add(capability)
    return frozenset(normalized)


def _preparation(*, state: str, request: dict[str, Any] | None,
                 control_plan: dict[str, Any] | None, reason: str | None,
                 required_controls: list[str], missing_capabilities: list[str]) -> dict[str, Any]:
    """Construct the fixed, JSON-safe execution-preparation envelope."""

    result = {
        "schema": "rust-execution-preparation/v1",
        "state": state,
        "request": request,
        "control_plan": control_plan,
        "reason": reason,
        "required_controls": required_controls,
        "missing_capabilities": missing_capabilities,
    }
    if set(result) != _PREPARATION_FIELDS:
        raise AssertionError("execution preparation shape changed")
    return result


def prepare_rust_execution(request: dict[str, Any], runtime_capabilities: Iterable[str] = (), *,
                           control_plan: dict[str, Any] | None = None) -> dict[str, Any]:
    """Prepare a Rust v1 request without weakening required scene/action controls.

    A current Rust v1 request has a closed shape and cannot carry control
    bundles.  Controls therefore become a hash-bound companion plan.  The
    plan is marked ready only when a *future*, explicitly negotiated runtime
    capability advertises ``video-generation-control-plan/v1``.  Supplying
    that token here does not itself prove that any deployed Rust runtime
    supports it.
    """

    normalized_request, embedded_controls = _split_request_controls(request)
    capabilities = _normalize_runtime_capabilities(runtime_capabilities)
    if control_plan is not None and embedded_controls:
        raise ValueError("provide controls as either embedded legacy fields or one companion plan")
    plan = (
        validate_control_plan(control_plan, normalized_request)
        if control_plan is not None
        else (build_control_plan(normalized_request, embedded_controls) if embedded_controls else None)
    )
    if plan is None:
        return _preparation(
            state="ready",
            request=normalized_request,
            control_plan=None,
            reason=None,
            required_controls=[],
            missing_capabilities=[],
        )

    required_controls = required_control_schemas(plan)
    missing_capabilities = sorted({CONTROL_PLAN_CAPABILITY} - capabilities)
    if missing_capabilities:
        return _preparation(
            state="blocked",
            request=None,
            control_plan=plan,
            reason="runtime_does_not_support_required_controls",
            required_controls=required_controls,
            missing_capabilities=missing_capabilities,
        )
    return _preparation(
        state="ready",
        request=normalized_request,
        control_plan=plan,
        reason=None,
        required_controls=required_controls,
        missing_capabilities=[],
    )


def append_generation_request(request: dict[str, Any]) -> dict[str, Any]:
    """Wrap a strictly Rust-v1-compatible request in its capability envelope.

    Direct scene/action controls are rejected: wrapping them would produce a
    JSON object the Rust v1 parser rejects.  Use :func:`prepare_rust_execution`
    to obtain a companion plan and a capability-gated execution decision.
    """

    normalized_request, controls = _split_request_controls(request)
    if controls:
        raise ValueError("Rust v1 generation requests cannot embed control bundles")
    return {"schema": "media-project-capability-request/v1",
            "operation": "append_generation_request", "record": normalized_request}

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

"""Fail-closed, provider-neutral adapter mapping; no network or credentials."""
from typing import Any

SUPPORTED = {"aliyun": {"wan"}, "kling": {"kling-video"}}
ERROR_CODES = {"invalid_request", "unauthorized", "rate_limited", "provider_unavailable", "timeout", "cancelled", "unknown"}

def build_provider_intent(provider: str, model: str, operation: str, request: dict[str, Any]) -> dict[str, Any]:
    if provider not in SUPPORTED or model not in SUPPORTED[provider] or operation not in {"create", "status", "cancel"}:
        raise ValueError("unsupported provider route or operation")
    if not isinstance(request, dict):
        raise ValueError("request must be an object")
    return {"provider": provider, "model": model, "operation": operation, "request": dict(request)}

def map_provider_status(raw_state: str, *, provider_task_id: str | None = None, artifact_ref: str | None = None) -> dict[str, Any]:
    state = {"pending": "queued", "processing": "running", "success": "succeeded", "failed": "failed", "cancelled": "cancelled"}.get(raw_state)
    if state is None:
        raise ValueError("unknown provider state; refusing to guess")
    result: dict[str, Any] = {"state": state}
    if provider_task_id: result["provider_task_id"] = provider_task_id
    if artifact_ref: result["artifact_ref"] = artifact_ref
    return result

def map_provider_error(raw_code: str, message: str = "") -> dict[str, Any]:
    code = {"400": "invalid_request", "401": "unauthorized", "429": "rate_limited", "500": "provider_unavailable", "504": "timeout", "CANCELLED": "cancelled"}.get(str(raw_code), "unknown")
    return {"code": code, "retryable": code in {"rate_limited", "provider_unavailable", "timeout"}, "message": message}

"""Strict companion plans for video controls unsupported by Rust v1.

The Rust ``video-generation-request/v1`` wire object intentionally has a small
closed shape.  Scene and action controls therefore travel in a separate,
content-addressed companion plan instead of being appended to that request and
silently discarded by an older consumer.  This module only validates and binds
the two objects; it does not authorize execution or call a provider.
"""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from typing import Any

from .action_generator import validate_action_control_bundle
from .scene_constraints import validate_scene_control_bundle


RUST_VIDEO_REQUEST_FIELDS = frozenset(
    {
        "schema",
        "request_id",
        "project_id",
        "image_artifact_ref",
        "story_spans",
        "prompt",
        "generation_tier",
    }
)

_RUST_VIDEO_REQUEST_REQUIRED_FIELDS = frozenset(RUST_VIDEO_REQUEST_FIELDS - {"generation_tier"})
_CONTROL_FIELDS = frozenset({"scene_control_bundle", "action_control_bundle"})
_REQUEST_ID = re.compile(r"^vid_[0-9a-f]{32}$", re.ASCII)
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,96}$", re.ASCII)
_ARTIFACT_REF = re.compile(r"^artifact://sha256/[0-9a-f]{64}$", re.ASCII)
_DIGEST = re.compile(r"^[0-9a-f]{64}$", re.ASCII)


def canonical_json_sha256(value: Any) -> str:
    """Hash JSON-safe data using one deterministic, key-sorted encoding.

    ``allow_nan=False`` is deliberate: non-standard JSON numbers would make a
    digest depend on the encoder rather than the wire contract.  The function
    accepts any JSON value, but rejects values that cannot be represented by
    standard UTF-8 JSON (including NaN, infinity, sets, bytes and cycles).
    """

    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("value must be canonically JSON serializable") from exc
    return hashlib.sha256(encoded).hexdigest()


def _utf8_len(value: str) -> int:
    """Return the length Rust's ``str::len`` uses for this UTF-8 string."""

    return len(value.encode("utf-8"))


def normalize_rust_video_request(request: dict[str, Any]) -> dict[str, Any]:
    """Validate and deep-copy the closed Rust video request v1 shape.

    The optional ``generation_tier`` mirrors Rust's ``Option<String>`` and the
    shared v1 JSON schema: it may be omitted, but when present it is exactly
    ``coarse`` or ``fine``.  Limits use UTF-8 byte lengths to match Rust's
    validation rather than Python's Unicode code-point count.
    """

    if not isinstance(request, dict):
        raise ValueError("Rust video request must be an object")
    keys = set(request)
    if not _RUST_VIDEO_REQUEST_REQUIRED_FIELDS <= keys or keys - RUST_VIDEO_REQUEST_FIELDS:
        raise ValueError("Rust video request has incomplete or unexpected fields")

    if request.get("schema") != "video-generation-request/v1":
        raise ValueError("video-generation-request/v1 required")

    request_id = request.get("request_id")
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        raise ValueError("request_id must match vid_<32 lowercase hex>")

    project_id = request.get("project_id")
    if not isinstance(project_id, str) or not _SAFE_ID.fullmatch(project_id):
        raise ValueError("project_id must use ASCII letters, digits, underscore or hyphen")

    image_ref = request.get("image_artifact_ref")
    if not isinstance(image_ref, str) or not _ARTIFACT_REF.fullmatch(image_ref):
        raise ValueError("image_artifact_ref must be a lowercase SHA-256 artifact reference")

    spans = request.get("story_spans")
    if not isinstance(spans, list) or not spans:
        raise ValueError("story_spans must be a non-empty list")
    for span in spans:
        if not isinstance(span, str) or not span.strip() or _utf8_len(span) > 512:
            raise ValueError("each story span must be non-blank and at most 512 UTF-8 bytes")

    prompt = request.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip() or _utf8_len(prompt) > 20_000:
        raise ValueError("prompt must be non-blank and at most 20000 UTF-8 bytes")

    if "generation_tier" in request:
        tier = request["generation_tier"]
        if not isinstance(tier, str) or tier not in {"coarse", "fine"}:
            raise ValueError("generation_tier must be coarse or fine")

    # All accepted fields have now been type-checked.  A deep copy prevents a
    # caller mutating a nested list after its request digest is recorded.
    return deepcopy(request)


def _validated_controls(controls: Any) -> dict[str, Any]:
    if not isinstance(controls, dict):
        raise ValueError("controls must be an object")
    keys = set(controls)
    if not keys or keys - _CONTROL_FIELDS:
        raise ValueError("controls must contain scene/action control bundles only")

    normalized: dict[str, Any] = {}
    if "scene_control_bundle" in controls:
        try:
            normalized["scene_control_bundle"] = validate_scene_control_bundle(
                controls["scene_control_bundle"]
            )
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError("invalid scene control bundle") from exc
    if "action_control_bundle" in controls:
        try:
            normalized["action_control_bundle"] = validate_action_control_bundle(
                controls["action_control_bundle"]
            )
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError("invalid action control bundle") from exc
    return normalized


def _validate_digest(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise ValueError(f"{field} must be a lowercase SHA-256 digest")
    return value


def _validate_plan_shape(plan: Any) -> None:
    if not isinstance(plan, dict):
        raise ValueError("control plan must be an object")
    expected = {
        "schema",
        "request_id",
        "request_sha256",
        "controls_sha256",
        "enforcement_required",
        "controls",
    }
    if set(plan) != expected:
        raise ValueError("control plan has incomplete or unexpected fields")
    if plan.get("schema") != "video-generation-control-plan/v1":
        raise ValueError("video-generation-control-plan/v1 required")
    if not isinstance(plan.get("request_id"), str) or not _REQUEST_ID.fullmatch(plan["request_id"]):
        raise ValueError("control plan request_id is invalid")
    _validate_digest(plan.get("request_sha256"), "request_sha256")
    _validate_digest(plan.get("controls_sha256"), "controls_sha256")
    if plan.get("enforcement_required") is not True:
        raise ValueError("control plan enforcement_required must be true")


def build_control_plan(request: dict[str, Any], controls: dict[str, Any]) -> dict[str, Any]:
    """Build a hash-bound companion plan for one strict Rust v1 request."""

    normalized_request = normalize_rust_video_request(request)
    normalized_controls = _validated_controls(controls)
    plan = {
        "schema": "video-generation-control-plan/v1",
        "request_id": normalized_request["request_id"],
        "request_sha256": canonical_json_sha256(normalized_request),
        "controls_sha256": canonical_json_sha256(normalized_controls),
        "enforcement_required": True,
        "controls": normalized_controls,
    }
    # Validate the exact object returned to callers, including the hashes and
    # the validator-normalized controls.
    return validate_control_plan(plan, normalized_request)


def validate_control_plan(plan: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    """Validate a plan and prove it still belongs to ``request``.

    The request is normalized independently, so adding an unknown field or
    changing a nested value cannot be hidden by reusing the old digest.
    """

    _validate_plan_shape(plan)
    normalized_request = normalize_rust_video_request(request)
    if plan["request_id"] != normalized_request["request_id"]:
        raise ValueError("control plan request_id does not match request")
    if plan["request_sha256"] != canonical_json_sha256(normalized_request):
        raise ValueError("control plan request hash does not match request")

    normalized_controls = _validated_controls(plan.get("controls"))
    if plan["controls_sha256"] != canonical_json_sha256(normalized_controls):
        raise ValueError("control plan controls hash does not match controls")
    return {
        "schema": plan["schema"],
        "request_id": plan["request_id"],
        "request_sha256": plan["request_sha256"],
        "controls_sha256": plan["controls_sha256"],
        "enforcement_required": True,
        "controls": normalized_controls,
    }


def required_control_schemas(plan: dict[str, Any]) -> list[str]:
    """Return the sorted schema identifiers required by a plan.

    This performs structural/hash-format and bundle validation available
    without a request.  Callers that need request binding must use
    :func:`validate_control_plan` first.
    """

    _validate_plan_shape(plan)
    controls = _validated_controls(plan.get("controls"))
    if plan["controls_sha256"] != canonical_json_sha256(controls):
        raise ValueError("control plan controls hash does not match controls")
    return sorted(bundle["schema"] for bundle in controls.values())


def validate_pipeline_control_plans(pipeline: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Validate the required plans in a controlled pipeline v2.

    JSON Schema can describe the companion-plan envelope but cannot prove that
    a plan is bound to the exact coarse/fine request.  This validator makes
    that relationship explicit, rejects duplicate or orphan stages, and
    returns plans keyed by their generation stage for an execution boundary.
    It does not make a pipeline immutable; callers must retain the pipeline
    and plans in an integrity-protected artifact store before execution.
    """

    if not isinstance(pipeline, dict) or pipeline.get("schema") != "video-generation-pipeline/v2":
        raise ValueError("video-generation-pipeline/v2 required")
    stages = pipeline.get("stages")
    if not isinstance(stages, list) or len(stages) != 4 or not isinstance(stages[0], dict):
        raise ValueError("pipeline coarse generation stage is invalid")
    coarse = stages[0]
    if coarse.get("stage") != "coarse_generation" or not isinstance(coarse.get("request"), dict):
        raise ValueError("pipeline coarse generation request is invalid")
    project_id = pipeline.get("project_id")
    if coarse["request"].get("project_id") != project_id:
        raise ValueError("pipeline project_id does not match coarse request")
    crop, supplement, assessment = stages[1:]
    if not all(isinstance(stage, dict) for stage in (crop, supplement, assessment)):
        raise ValueError("pipeline non-generation stages are invalid")
    if crop.get("stage") != "crop" or crop.get("source_request_id") != coarse["request"].get("request_id"):
        raise ValueError("pipeline crop stage is not bound to coarse request")
    if supplement.get("stage") != "supplement" or supplement.get("source_request_id") != coarse["request"].get("request_id"):
        raise ValueError("pipeline supplement stage is not bound to coarse request")
    if assessment.get("stage") != "quality_assessment" or assessment.get("source_request_id") != coarse["request"].get("request_id"):
        raise ValueError("pipeline quality stage is not bound to coarse request")

    expected_requests = {"coarse_generation": coarse["request"]}
    fine = pipeline.get("fine_request")
    if fine is not None:
        if not isinstance(fine, dict) or fine.get("stage") != "fine_generation" or not isinstance(fine.get("request"), dict):
            raise ValueError("pipeline fine generation request is invalid")
        if fine.get("source_request_id") != coarse["request"].get("request_id"):
            raise ValueError("pipeline fine request is not bound to coarse request")
        if fine["request"].get("project_id") != project_id:
            raise ValueError("pipeline project_id does not match fine request")
        expected_requests["fine_generation"] = fine["request"]

    entries = pipeline.get("control_plans")
    if not isinstance(entries, list) or not entries:
        raise ValueError("controlled pipeline requires at least one control plan")
    plans: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"stage", "plan"}:
            raise ValueError("control plan entry has incomplete or unexpected fields")
        stage = entry.get("stage")
        if stage not in expected_requests or stage in plans:
            raise ValueError("control plan stage is duplicate or does not match a request")
        plans[stage] = validate_control_plan(entry.get("plan"), expected_requests[stage])
    if set(plans) != set(expected_requests):
        raise ValueError("every controlled generation request requires exactly one control plan")
    return plans


__all__ = [
    "RUST_VIDEO_REQUEST_FIELDS",
    "canonical_json_sha256",
    "normalize_rust_video_request",
    "build_control_plan",
    "validate_control_plan",
    "required_control_schemas",
    "validate_pipeline_control_plans",
]

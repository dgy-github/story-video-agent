"""Artifact-bound execution profiles and receipts for simulated video runs.

The planning pipeline deliberately remains provider-neutral and keeps the Rust
``video-generation-request/v1`` wire object closed.  A request alone cannot
prove that a later crop, supplement, quality check, or fine-generation step
used the media emitted by the previous step.  This module defines that missing
lineage boundary without pretending that the current Python process is the
production Rust capability.

All helpers are deterministic and fail closed.  They are used by the local
simulator to produce ``simulated_contract_only`` evidence; a production
runtime must independently verify the same contracts and persist receipts
atomically before it can make execution claims.
"""

from __future__ import annotations

from copy import deepcopy
import re
from typing import Any

from .control_plan import canonical_json_sha256, normalize_rust_video_request
from .quality import VIDEO_THRESHOLDS


ARTIFACT_DESCRIPTOR_SCHEMA = "video-artifact/v1"
EXECUTION_PROFILE_SCHEMA = "video-execution-profile/v1"
QUALITY_EVIDENCE_SCHEMA = "video-quality-evidence/v1"
STAGE_RECEIPT_SCHEMA = "video-stage-receipt/v1"
VIDEO_RUN_SCHEMA = "video-run/v1"

GENERATION_STAGES = ("coarse_generation", "fine_generation")
RUN_STAGES = ("coarse_generation", "crop", "supplement", "quality_assessment", "fine_generation")
TERMINAL_RECEIPT_STATES = frozenset({"succeeded", "failed", "cancelled"})
RUN_STATES = frozenset({"succeeded", "quality_rejected", "failed", "cancelled"})
_DIGEST = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
_ARTIFACT_REF = re.compile(r"^artifact://sha256/([0-9a-f]{64})$", re.ASCII)
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$", re.ASCII)
_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "video/mp4", "video/webm"})


def _require_digest(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise ValueError(f"{field} must be a lowercase SHA-256 digest")
    return value


def _require_safe_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID.fullmatch(value):
        raise ValueError(f"{field} must be an ASCII identifier")
    return value


def artifact_sha256_from_ref(artifact_ref: Any) -> str:
    """Return the digest embedded in an immutable artifact reference."""

    if not isinstance(artifact_ref, str):
        raise ValueError("artifact_ref must be a content-addressed SHA-256 reference")
    match = _ARTIFACT_REF.fullmatch(artifact_ref)
    if match is None:
        raise ValueError("artifact_ref must be a content-addressed SHA-256 reference")
    return match.group(1)


def build_artifact_descriptor(artifact_ref: str, mime_type: str) -> dict[str, str]:
    """Describe an artifact using both its immutable URI and explicit digest."""

    return validate_artifact_descriptor({
        "schema": ARTIFACT_DESCRIPTOR_SCHEMA,
        "artifact_ref": artifact_ref,
        "sha256": artifact_sha256_from_ref(artifact_ref),
        "mime_type": mime_type,
    })


def validate_artifact_descriptor(descriptor: Any) -> dict[str, str]:
    """Validate a portable artifact descriptor without loading its bytes."""

    if not isinstance(descriptor, dict) or set(descriptor) != {
        "schema", "artifact_ref", "sha256", "mime_type",
    }:
        raise ValueError("video artifact descriptor fields are incomplete or unexpected")
    if descriptor.get("schema") != ARTIFACT_DESCRIPTOR_SCHEMA:
        raise ValueError("video-artifact/v1 required")
    digest = artifact_sha256_from_ref(descriptor.get("artifact_ref"))
    if _require_digest(descriptor.get("sha256"), "artifact sha256") != digest:
        raise ValueError("artifact_ref and sha256 must name the same content")
    mime_type = descriptor.get("mime_type")
    if mime_type not in _MIME_TYPES:
        raise ValueError("unsupported artifact mime_type")
    return {
        "schema": ARTIFACT_DESCRIPTOR_SCHEMA,
        "artifact_ref": descriptor["artifact_ref"],
        "sha256": digest,
        "mime_type": mime_type,
    }


def _validate_artifact_list(value: Any, field: str, *, allow_empty: bool) -> list[dict[str, str]]:
    if not isinstance(value, list) or (not allow_empty and not value):
        raise ValueError(f"{field} must be a {'possibly empty' if allow_empty else 'non-empty'} artifact list")
    normalized = [validate_artifact_descriptor(item) for item in value]
    identities = [_artifact_identity(item) for item in normalized]
    if len(set(identities)) != len(identities):
        raise ValueError(f"{field} cannot contain duplicate artifacts")
    return normalized


def _artifact_identity(descriptor: dict[str, str]) -> tuple[str, str, str]:
    return descriptor["artifact_ref"], descriptor["sha256"], descriptor["mime_type"]


def _same_artifacts(left: list[dict[str, str]], right: list[dict[str, str]]) -> bool:
    return [_artifact_identity(item) for item in left] == [_artifact_identity(item) for item in right]


def _validate_render(value: Any) -> dict[str, int]:
    if not isinstance(value, dict) or set(value) != {"fps", "frame_count", "width", "height"}:
        raise ValueError("render requires fps, frame_count, width and height")
    normalized: dict[str, int] = {}
    limits = {"fps": (1, 120), "frame_count": (1, 100_000), "width": (16, 16_384), "height": (16, 16_384)}
    for name, (minimum, maximum) in limits.items():
        item = value.get(name)
        if not isinstance(item, int) or isinstance(item, bool) or not minimum <= item <= maximum:
            raise ValueError(f"render {name} is out of range")
        normalized[name] = item
    return normalized


def _validate_route(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or set(value) != {"provider", "model"}:
        raise ValueError("execution route requires provider and model")
    result = {}
    for name in ("provider", "model"):
        item = value.get(name)
        if not isinstance(item, str) or not item.strip() or item != item.strip():
            raise ValueError(f"execution route {name} must be a non-blank string")
        result[name] = item
    return result


def build_video_execution_profile(
    request: dict[str, Any], *, stage: str, input_artifacts: dict[str, dict[str, str]],
    route: dict[str, str], profile_id: str, render: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Bind one strict Rust request to the media it is meant to execute on.

    ``fine_generation`` uses a ``source_video`` descriptor even though Rust's
    currently locked v1 request only carries an image reference.  That split is
    intentional: the profile is a future-capability companion, not an attempt
    to smuggle a video URI into the closed Rust wire request.
    """

    normalized_request = normalize_rust_video_request(request)
    if stage not in GENERATION_STAGES:
        raise ValueError("execution profile stage must be a generation stage")
    result = {
        "schema": EXECUTION_PROFILE_SCHEMA,
        "profile_id": profile_id,
        "stage": stage,
        "request_id": normalized_request["request_id"],
        "request_sha256": canonical_json_sha256(normalized_request),
        "prompt_sha256": canonical_json_sha256(normalized_request["prompt"]),
        "input_mode": "image_to_video" if stage == "coarse_generation" else "video_to_video",
        "input_artifacts": input_artifacts,
        "render": render or {"fps": 16, "frame_count": 81, "width": 1280, "height": 720},
        "route": route,
    }
    return validate_video_execution_profile(result, normalized_request)


def validate_video_execution_profile(
    profile: Any, request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate an execution profile, and optionally prove request binding."""

    expected = {
        "schema", "profile_id", "stage", "request_id", "request_sha256", "prompt_sha256",
        "input_mode", "input_artifacts", "render", "route",
    }
    if not isinstance(profile, dict) or set(profile) != expected:
        raise ValueError("video execution profile fields are incomplete or unexpected")
    if profile.get("schema") != EXECUTION_PROFILE_SCHEMA:
        raise ValueError("video-execution-profile/v1 required")
    result = {"schema": EXECUTION_PROFILE_SCHEMA}
    result["profile_id"] = _require_safe_id(profile.get("profile_id"), "profile_id")
    stage = profile.get("stage")
    if stage not in GENERATION_STAGES:
        raise ValueError("execution profile stage must be a generation stage")
    result["stage"] = stage
    result["request_id"] = _require_safe_id(profile.get("request_id"), "request_id")
    result["request_sha256"] = _require_digest(profile.get("request_sha256"), "request_sha256")
    result["prompt_sha256"] = _require_digest(profile.get("prompt_sha256"), "prompt_sha256")
    expected_mode = "image_to_video" if stage == "coarse_generation" else "video_to_video"
    if profile.get("input_mode") != expected_mode:
        raise ValueError("execution profile input_mode does not match its stage")
    result["input_mode"] = expected_mode
    inputs = profile.get("input_artifacts")
    expected_key = "source_image" if stage == "coarse_generation" else "source_video"
    if not isinstance(inputs, dict) or set(inputs) != {expected_key}:
        raise ValueError("execution profile input artifacts do not match its stage")
    descriptor = validate_artifact_descriptor(inputs[expected_key])
    expected_prefix = "image/" if stage == "coarse_generation" else "video/"
    if not descriptor["mime_type"].startswith(expected_prefix):
        raise ValueError("execution profile input mime_type does not match its stage")
    result["input_artifacts"] = {expected_key: descriptor}
    result["render"] = _validate_render(profile.get("render"))
    result["route"] = _validate_route(profile.get("route"))
    if request is not None:
        normalized_request = normalize_rust_video_request(request)
        if result["request_id"] != normalized_request["request_id"]:
            raise ValueError("execution profile request_id does not match request")
        if result["request_sha256"] != canonical_json_sha256(normalized_request):
            raise ValueError("execution profile request hash does not match request")
        if result["prompt_sha256"] != canonical_json_sha256(normalized_request["prompt"]):
            raise ValueError("execution profile prompt hash does not match request")
        if stage == "coarse_generation" and descriptor["artifact_ref"] != normalized_request["image_artifact_ref"]:
            raise ValueError("coarse execution profile input does not match request image")
    return result


def _assessment_dimensions(assessment: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    if (not isinstance(assessment, dict) or not isinstance(assessment.get("passed"), bool)
            or not isinstance(assessment.get("metrics"), dict)
            or not isinstance(assessment.get("failures"), list)):
        raise ValueError("quality assessment must contain passed, metrics and failures")
    failure_reasons: dict[str, str] = {}
    gate_failures: list[dict[str, str]] = []
    for failure in assessment["failures"]:
        if not isinstance(failure, dict):
            raise ValueError("quality assessment failures must be objects")
        metric, reason = failure.get("metric"), failure.get("reason")
        if not isinstance(metric, str) or not metric.strip() or not isinstance(reason, str) or not reason.strip():
            raise ValueError("quality assessment failure needs metric and reason")
        if metric in failure_reasons:
            raise ValueError("quality assessment cannot repeat a failed metric")
        failure_reasons[metric] = reason
        gate_failures.append({"metric": metric, "reason": reason})
    dimensions: list[dict[str, Any]] = []
    for name, threshold in VIDEO_THRESHOLDS.items():
        score = assessment["metrics"].get(name)
        if isinstance(score, (int, float)) and not isinstance(score, bool) and 0 <= score <= 1:
            score = float(score)
            decision = "passed" if score >= threshold else "below_threshold"
        else:
            score = None
            decision = "missing_or_invalid"
        if name in failure_reasons and decision == "passed":
            # A trusted planning gate may add an artifact-specific reason that
            # shares a metric name; it cannot still claim this dimension passed.
            decision = "below_threshold"
        dimensions.append({"name": name, "score": score, "threshold": threshold, "decision": decision})
    if assessment["passed"] and (gate_failures or any(item["decision"] != "passed" for item in dimensions)):
        raise ValueError("quality assessment passed flag contradicts its evidence")
    if not assessment["passed"] and not gate_failures:
        raise ValueError("rejected quality assessment requires a failure")
    return dimensions, gate_failures


def build_quality_evidence(
    evaluated_artifact: dict[str, str], assessment: dict[str, Any], *, evaluator_id: str,
    evaluator_version: str, simulated: bool,
) -> dict[str, Any]:
    """Turn a completed quality assessment into artifact-bound evidence."""

    dimensions, gate_failures = _assessment_dimensions(assessment)
    result = {
        "schema": QUALITY_EVIDENCE_SCHEMA,
        "evaluated_artifact": evaluated_artifact,
        "evaluator": {"id": evaluator_id, "version": evaluator_version, "simulated": simulated},
        "dimensions": dimensions,
        "gate_failures": gate_failures,
        "overall_decision": "passed" if assessment["passed"] else "rejected",
        "assessment_sha256": canonical_json_sha256(assessment),
    }
    return validate_quality_evidence(result)


def validate_quality_evidence(evidence: Any) -> dict[str, Any]:
    """Validate evidence and ensure its decision matches every listed gate."""

    expected = {
        "schema", "evaluated_artifact", "evaluator", "dimensions", "gate_failures",
        "overall_decision", "assessment_sha256",
    }
    if not isinstance(evidence, dict) or set(evidence) != expected:
        raise ValueError("quality evidence fields are incomplete or unexpected")
    if evidence.get("schema") != QUALITY_EVIDENCE_SCHEMA:
        raise ValueError("video-quality-evidence/v1 required")
    evaluator = evidence.get("evaluator")
    if (not isinstance(evaluator, dict) or set(evaluator) != {"id", "version", "simulated"}
            or not isinstance(evaluator.get("id"), str) or not evaluator["id"].strip()
            or not isinstance(evaluator.get("version"), str) or not evaluator["version"].strip()
            or not isinstance(evaluator.get("simulated"), bool)):
        raise ValueError("quality evidence evaluator is invalid")
    dimensions = evidence.get("dimensions")
    if not isinstance(dimensions, list) or len(dimensions) != len(VIDEO_THRESHOLDS):
        raise ValueError("quality evidence must cover every video dimension")
    normalized_dimensions: list[dict[str, Any]] = []
    expected_names = list(VIDEO_THRESHOLDS)
    for name, dimension in zip(expected_names, dimensions):
        if not isinstance(dimension, dict) or set(dimension) != {"name", "score", "threshold", "decision"}:
            raise ValueError("quality evidence dimension is invalid")
        if dimension.get("name") != name or dimension.get("threshold") != VIDEO_THRESHOLDS[name]:
            raise ValueError("quality evidence dimension does not match the quality policy")
        score = dimension.get("score")
        if score is None:
            expected_decision = "missing_or_invalid"
        elif isinstance(score, (int, float)) and not isinstance(score, bool) and 0 <= score <= 1:
            score = float(score)
            expected_decision = "passed" if score >= VIDEO_THRESHOLDS[name] else "below_threshold"
        else:
            raise ValueError("quality evidence score is invalid")
        if dimension.get("decision") != expected_decision:
            raise ValueError("quality evidence dimension decision contradicts its score")
        normalized_dimensions.append({
            "name": name, "score": score, "threshold": VIDEO_THRESHOLDS[name],
            "decision": expected_decision,
        })
    failures = evidence.get("gate_failures")
    if not isinstance(failures, list):
        raise ValueError("quality evidence gate_failures must be a list")
    normalized_failures: list[dict[str, str]] = []
    seen_failures: set[tuple[str, str]] = set()
    for failure in failures:
        if (not isinstance(failure, dict) or set(failure) != {"metric", "reason"}
                or not isinstance(failure.get("metric"), str) or not failure["metric"].strip()
                or not isinstance(failure.get("reason"), str) or not failure["reason"].strip()):
            raise ValueError("quality evidence gate failure is invalid")
        item = (failure["metric"], failure["reason"])
        if item in seen_failures:
            raise ValueError("quality evidence cannot repeat a gate failure")
        seen_failures.add(item)
        normalized_failures.append({"metric": item[0], "reason": item[1]})
    computed = "passed" if not normalized_failures and all(
        item["decision"] == "passed" for item in normalized_dimensions
    ) else "rejected"
    if evidence.get("overall_decision") != computed:
        raise ValueError("quality evidence overall decision contradicts its gates")
    return {
        "schema": QUALITY_EVIDENCE_SCHEMA,
        "evaluated_artifact": validate_artifact_descriptor(evidence.get("evaluated_artifact")),
        "evaluator": {"id": evaluator["id"], "version": evaluator["version"], "simulated": evaluator["simulated"]},
        "dimensions": normalized_dimensions,
        "gate_failures": normalized_failures,
        "overall_decision": computed,
        "assessment_sha256": _require_digest(evidence.get("assessment_sha256"), "assessment_sha256"),
    }


def quality_evidence_sha256(evidence: dict[str, Any]) -> str:
    """Return the digest used to bind a quality receipt to its evidence."""

    return canonical_json_sha256(validate_quality_evidence(evidence))


def build_stage_receipt(
    *, receipt_id: str, run_id: str, stage: str, attempt: int, status: str,
    parent_receipt_sha256: str | None, input_artifacts: list[dict[str, str]],
    output_artifacts: list[dict[str, str]], execution_profile_sha256: str | None = None,
    quality_evidence_sha256_value: str | None = None, provider_task_id: str | None = None,
    error: str | None = None, simulated: bool,
) -> dict[str, Any]:
    """Build one append-only execution receipt with fixed fields."""

    return validate_stage_receipt({
        "schema": STAGE_RECEIPT_SCHEMA,
        "receipt_id": receipt_id,
        "run_id": run_id,
        "stage": stage,
        "attempt": attempt,
        "status": status,
        "parent_receipt_sha256": parent_receipt_sha256,
        "input_artifacts": input_artifacts,
        "output_artifacts": output_artifacts,
        "execution_profile_sha256": execution_profile_sha256,
        "quality_evidence_sha256": quality_evidence_sha256_value,
        "provider_task_id": provider_task_id,
        "error": error,
        "simulated": simulated,
    })


def validate_stage_receipt(receipt: Any) -> dict[str, Any]:
    """Validate a receipt's local invariants; lineage is checked by a run."""

    expected = {
        "schema", "receipt_id", "run_id", "stage", "attempt", "status", "parent_receipt_sha256",
        "input_artifacts", "output_artifacts", "execution_profile_sha256", "quality_evidence_sha256",
        "provider_task_id", "error", "simulated",
    }
    if not isinstance(receipt, dict) or set(receipt) != expected:
        raise ValueError("video stage receipt fields are incomplete or unexpected")
    if receipt.get("schema") != STAGE_RECEIPT_SCHEMA:
        raise ValueError("video-stage-receipt/v1 required")
    result: dict[str, Any] = {"schema": STAGE_RECEIPT_SCHEMA}
    result["receipt_id"] = _require_safe_id(receipt.get("receipt_id"), "receipt_id")
    result["run_id"] = _require_safe_id(receipt.get("run_id"), "run_id")
    stage = receipt.get("stage")
    if stage not in RUN_STAGES:
        raise ValueError("unsupported video stage receipt stage")
    result["stage"] = stage
    attempt = receipt.get("attempt")
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        raise ValueError("receipt attempt must be a positive integer")
    result["attempt"] = attempt
    status = receipt.get("status")
    if status not in TERMINAL_RECEIPT_STATES:
        raise ValueError("receipt status must be terminal")
    result["status"] = status
    parent = receipt.get("parent_receipt_sha256")
    if parent is not None:
        parent = _require_digest(parent, "parent_receipt_sha256")
    result["parent_receipt_sha256"] = parent
    result["input_artifacts"] = _validate_artifact_list(receipt.get("input_artifacts"), "receipt input_artifacts", allow_empty=False)
    result["output_artifacts"] = _validate_artifact_list(receipt.get("output_artifacts"), "receipt output_artifacts", allow_empty=True)
    profile = receipt.get("execution_profile_sha256")
    if profile is not None:
        profile = _require_digest(profile, "execution_profile_sha256")
    evidence = receipt.get("quality_evidence_sha256")
    if evidence is not None:
        evidence = _require_digest(evidence, "quality_evidence_sha256")
    result["execution_profile_sha256"] = profile
    result["quality_evidence_sha256"] = evidence
    task_id = receipt.get("provider_task_id")
    if task_id is not None and (not isinstance(task_id, str) or not task_id.strip()):
        raise ValueError("provider_task_id must be null or non-blank")
    result["provider_task_id"] = task_id
    error = receipt.get("error")
    if error is not None and (not isinstance(error, str) or not error.strip()):
        raise ValueError("receipt error must be null or non-blank")
    result["error"] = error
    if not isinstance(receipt.get("simulated"), bool):
        raise ValueError("receipt simulated must be boolean")
    result["simulated"] = receipt["simulated"]
    if status == "succeeded":
        if error is not None:
            raise ValueError("successful receipt cannot contain an error")
        if stage == "quality_assessment":
            if result["output_artifacts"] or evidence is None or profile is not None:
                raise ValueError("quality receipt must only carry quality evidence")
        else:
            if not result["output_artifacts"] or evidence is not None:
                raise ValueError("successful media receipt must carry outputs and no quality evidence")
            if (stage in GENERATION_STAGES) != (profile is not None):
                raise ValueError("only generation receipts may carry an execution profile")
    else:
        if result["output_artifacts"] or evidence is not None or error is None:
            raise ValueError("failed or cancelled receipt needs an error and no outputs/evidence")
        if stage not in GENERATION_STAGES and profile is not None:
            raise ValueError("only generation receipts may carry an execution profile")
    return result


def stage_receipt_sha256(receipt: dict[str, Any]) -> str:
    """Return the digest a child receipt uses as its immutable parent link."""

    return canonical_json_sha256(validate_stage_receipt(receipt))


def build_video_run(
    *, run_id: str, pipeline: dict[str, Any], state: str, execution_profiles: list[dict[str, Any]],
    receipts: list[dict[str, Any]], quality_evidence: dict[str, Any] | None,
    latest_artifact: dict[str, str] | None,
) -> dict[str, Any]:
    """Build a contract-only, artifact-driven video run manifest."""

    return validate_video_run({
        "schema": VIDEO_RUN_SCHEMA,
        "run_id": run_id,
        "pipeline_sha256": canonical_json_sha256(pipeline),
        "mode": "simulated_contract_only",
        "state": state,
        "execution_profiles": execution_profiles,
        "receipts": receipts,
        "quality_evidence": quality_evidence,
        "latest_artifact": latest_artifact,
    }, pipeline=pipeline)


def validate_video_run(run: Any, *, pipeline: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate receipt ordering, artifact lineage and quality-gated fine work."""

    expected = {
        "schema", "run_id", "pipeline_sha256", "mode", "state", "execution_profiles", "receipts",
        "quality_evidence", "latest_artifact",
    }
    if not isinstance(run, dict) or set(run) != expected:
        raise ValueError("video run fields are incomplete or unexpected")
    if run.get("schema") != VIDEO_RUN_SCHEMA or run.get("mode") != "simulated_contract_only":
        raise ValueError("video-run/v1 simulated contract-only manifest required")
    result: dict[str, Any] = {
        "schema": VIDEO_RUN_SCHEMA,
        "run_id": _require_safe_id(run.get("run_id"), "run_id"),
        "pipeline_sha256": _require_digest(run.get("pipeline_sha256"), "pipeline_sha256"),
        "mode": "simulated_contract_only",
    }
    if pipeline is not None and result["pipeline_sha256"] != canonical_json_sha256(pipeline):
        raise ValueError("video run pipeline hash does not match its pipeline")
    if run.get("state") not in RUN_STATES:
        raise ValueError("unsupported video run state")
    result["state"] = run["state"]
    profiles = run.get("execution_profiles")
    if not isinstance(profiles, list) or not profiles:
        raise ValueError("video run requires execution profiles")
    normalized_profiles = [validate_video_execution_profile(profile) for profile in profiles]
    profile_digests = [canonical_json_sha256(profile) for profile in normalized_profiles]
    if len(set(profile_digests)) != len(profile_digests):
        raise ValueError("video run cannot repeat an execution profile")
    result["execution_profiles"] = normalized_profiles
    receipts_value = run.get("receipts")
    if not isinstance(receipts_value, list) or not receipts_value:
        raise ValueError("video run requires at least one receipt")
    receipts = [validate_stage_receipt(receipt) for receipt in receipts_value]
    if any(receipt["run_id"] != result["run_id"] for receipt in receipts):
        raise ValueError("receipt run_id does not match video run")
    if len({receipt["receipt_id"] for receipt in receipts}) != len(receipts):
        raise ValueError("video run cannot repeat receipt IDs")
    if len(receipts) > len(RUN_STAGES):
        raise ValueError("video run has too many receipts for one attempt")
    for index, receipt in enumerate(receipts):
        if receipt["stage"] != RUN_STAGES[index] or receipt["attempt"] != 1:
            raise ValueError("video run receipts must follow one ordered first-attempt path")
        expected_parent = None if index == 0 else stage_receipt_sha256(receipts[index - 1])
        if receipt["parent_receipt_sha256"] != expected_parent:
            raise ValueError("video run receipt parent link is invalid")
    profile_by_digest = dict(zip(profile_digests, normalized_profiles))
    referenced_profile_digests: set[str] = set()
    for receipt in receipts:
        profile_digest = receipt["execution_profile_sha256"]
        if profile_digest is None:
            continue
        profile = profile_by_digest.get(profile_digest)
        if profile is None or profile["stage"] != receipt["stage"]:
            raise ValueError("generation receipt does not reference its matching execution profile")
        # The request hash alone is insufficient: a receipt could otherwise
        # claim that it generated from a different image/video while still
        # pointing at a valid profile.  Both descriptions must name exactly
        # the same immutable input artifact.
        profile_inputs = list(profile["input_artifacts"].values())
        if not _same_artifacts(receipt["input_artifacts"], profile_inputs):
            raise ValueError("generation receipt input does not match its execution profile")
        referenced_profile_digests.add(profile_digest)
    if set(profile_digests) != referenced_profile_digests:
        raise ValueError("video run cannot retain an unreferenced execution profile")
    if pipeline is not None:
        requests = {"coarse_generation": pipeline.get("stages", [{}])[0].get("request")}
        fine = pipeline.get("fine_request")
        if isinstance(fine, dict):
            requests["fine_generation"] = fine.get("request")
        for profile in normalized_profiles:
            request = requests.get(profile["stage"])
            if not isinstance(request, dict):
                raise ValueError("execution profile stage has no matching pipeline request")
            validate_video_execution_profile(profile, request)
    for index in range(1, len(receipts)):
        previous, current = receipts[index - 1], receipts[index]
        if previous["status"] != "succeeded":
            raise ValueError("a run cannot continue after a terminal non-success receipt")
        if current["stage"] == "fine_generation":
            expected_inputs = receipts[index - 1]["input_artifacts"]
        else:
            expected_inputs = previous["output_artifacts"]
        if not _same_artifacts(current["input_artifacts"], expected_inputs):
            raise ValueError("video run stage input does not match its lineage parent")
    evidence_value = run.get("quality_evidence")
    quality_receipts = [receipt for receipt in receipts if receipt["stage"] == "quality_assessment"]
    if quality_receipts:
        quality_receipt = quality_receipts[0]
        if quality_receipt["status"] == "succeeded":
            evidence = validate_quality_evidence(evidence_value)
            if not evidence["evaluator"]["simulated"]:
                raise ValueError("simulated-contract run requires simulated quality evidence")
            if quality_receipt["quality_evidence_sha256"] != quality_evidence_sha256(evidence):
                raise ValueError("quality receipt does not bind its quality evidence")
            if _artifact_identity(evidence["evaluated_artifact"]) != _artifact_identity(quality_receipt["input_artifacts"][0]):
                raise ValueError("quality evidence did not evaluate the lineage artifact")
            if pipeline is not None:
                stages = pipeline.get("stages")
                if not isinstance(stages, list) or len(stages) != 4 or not isinstance(stages[3], dict):
                    raise ValueError("video run pipeline has no canonical quality assessment stage")
                expected_evidence = build_quality_evidence(
                    evidence["evaluated_artifact"], stages[3],
                    evaluator_id=evidence["evaluator"]["id"],
                    evaluator_version=evidence["evaluator"]["version"],
                    simulated=evidence["evaluator"]["simulated"],
                )
                if expected_evidence != evidence:
                    raise ValueError("quality evidence does not match its pipeline assessment")
            result["quality_evidence"] = evidence
        else:
            if evidence_value is not None:
                raise ValueError("non-success quality receipt cannot carry quality evidence")
            result["quality_evidence"] = None
    elif evidence_value is not None:
        raise ValueError("video run cannot carry quality evidence without a quality receipt")
    else:
        result["quality_evidence"] = None
    if any(not receipt["simulated"] for receipt in receipts):
        raise ValueError("simulated-contract run requires simulated receipts")
    latest = run.get("latest_artifact")
    if latest is not None:
        latest = validate_artifact_descriptor(latest)
    last = receipts[-1]
    if result["state"] == "succeeded":
        if len(receipts) != len(RUN_STAGES) or last["status"] != "succeeded":
            raise ValueError("successful video run requires every stage to succeed")
        if result["quality_evidence"] is None or result["quality_evidence"]["overall_decision"] != "passed":
            raise ValueError("fine generation requires passed quality evidence")
        if latest is None or not _same_artifacts([latest], last["output_artifacts"]):
            raise ValueError("successful video run latest artifact must be fine output")
    elif result["state"] == "quality_rejected":
        if last["stage"] != "quality_assessment" or last["status"] != "succeeded":
            raise ValueError("quality-rejected run must end with quality assessment")
        if result["quality_evidence"] is None or result["quality_evidence"]["overall_decision"] != "rejected":
            raise ValueError("quality-rejected run requires rejected quality evidence")
        if latest is None or not _same_artifacts([latest], last["input_artifacts"]):
            raise ValueError("quality-rejected run latest artifact must be evaluated media")
    else:
        if last["status"] != result["state"] or latest is not None:
            raise ValueError("failed/cancelled run must stop at its terminal receipt without latest artifact")
    result["receipts"] = receipts
    result["latest_artifact"] = latest
    return deepcopy(result)


__all__ = [
    "ARTIFACT_DESCRIPTOR_SCHEMA", "EXECUTION_PROFILE_SCHEMA", "QUALITY_EVIDENCE_SCHEMA",
    "STAGE_RECEIPT_SCHEMA", "VIDEO_RUN_SCHEMA", "GENERATION_STAGES", "RUN_STAGES",
    "artifact_sha256_from_ref", "build_artifact_descriptor", "validate_artifact_descriptor",
    "build_video_execution_profile", "validate_video_execution_profile", "build_quality_evidence",
    "validate_quality_evidence", "quality_evidence_sha256", "build_stage_receipt",
    "validate_stage_receipt", "stage_receipt_sha256", "build_video_run", "validate_video_run",
]

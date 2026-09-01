"""Durable checkpoints for the local, contract-only video-run simulator.

The public ``video-run/v1`` manifest is intentionally terminal-only.  A
process can still stop between two terminal stages, though, so the simulator
keeps a separate internal checkpoint in the same atomic state file as task
and budget data.  This module validates that checkpoint without presenting it
as a Rust or provider contract.
"""

from __future__ import annotations

from copy import deepcopy
import re
from typing import Any

from .artifact_lineage import (
    RUN_STAGES,
    quality_evidence_sha256,
    stage_receipt_sha256,
    validate_artifact_descriptor,
    validate_quality_evidence,
    validate_stage_receipt,
    validate_video_execution_profile,
)
from .control_plan import canonical_json_sha256


CHECKPOINT_SCHEMA = "simulated-video-run-checkpoint/v1"
CHECKPOINT_STATES = frozenset({"running", "succeeded", "quality_rejected", "failed", "cancelled"})
_CHECKPOINT_FIELDS = frozenset({
    "schema", "run_id", "pipeline_sha256", "state", "next_stage",
    "current_request_id", "execution_profiles", "receipts", "quality_evidence",
    "latest_artifact", "cancel_requested", "submitted", "revision",
})
_DIGEST = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$", re.ASCII)


def _require_digest(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise ValueError(f"{field} must be a lowercase SHA-256 digest")
    return value


def _require_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID.fullmatch(value):
        raise ValueError(f"{field} must be an ASCII identifier")
    return value


def _validate_receipt_prefix(receipts_value: Any, run_id: str) -> list[dict[str, Any]]:
    if not isinstance(receipts_value, list) or len(receipts_value) > len(RUN_STAGES):
        raise ValueError("checkpoint receipts must be an ordered stage prefix")
    receipts = [validate_stage_receipt(receipt) for receipt in receipts_value]
    if any(receipt["run_id"] != run_id for receipt in receipts):
        raise ValueError("checkpoint receipt run_id does not match checkpoint")
    if len({receipt["receipt_id"] for receipt in receipts}) != len(receipts):
        raise ValueError("checkpoint cannot repeat receipt IDs")
    for index, receipt in enumerate(receipts):
        if receipt["stage"] != RUN_STAGES[index] or receipt["attempt"] != 1:
            raise ValueError("checkpoint receipts must follow the first-attempt stage order")
        expected_parent = None if index == 0 else stage_receipt_sha256(receipts[index - 1])
        if receipt["parent_receipt_sha256"] != expected_parent:
            raise ValueError("checkpoint receipt parent link is invalid")
        if not receipt["simulated"]:
            raise ValueError("checkpoint receipts must be simulated")
        if index:
            previous = receipts[index - 1]
            if previous["status"] != "succeeded":
                raise ValueError("checkpoint cannot continue after a terminal non-success receipt")
            expected_inputs = (
                previous["input_artifacts"]
                if receipt["stage"] == "fine_generation"
                else previous["output_artifacts"]
            )
            if receipt["input_artifacts"] != expected_inputs:
                raise ValueError("checkpoint receipt input does not match its lineage parent")
    return receipts


def _validate_quality_binding(
    evidence_value: Any, receipts: list[dict[str, Any]],
) -> dict[str, Any] | None:
    quality_receipts = [receipt for receipt in receipts if receipt["stage"] == "quality_assessment"]
    if not quality_receipts:
        if evidence_value is not None:
            raise ValueError("checkpoint cannot carry quality evidence without a quality receipt")
        return None
    quality_receipt = quality_receipts[0]
    if quality_receipt["status"] != "succeeded":
        if evidence_value is not None:
            raise ValueError("failed quality receipt cannot carry quality evidence")
        return None
    evidence = validate_quality_evidence(evidence_value)
    if not evidence["evaluator"]["simulated"]:
        raise ValueError("checkpoint quality evidence must be simulated")
    if quality_receipt["quality_evidence_sha256"] != quality_evidence_sha256(evidence):
        raise ValueError("checkpoint quality receipt does not bind evidence")
    if not quality_receipt["input_artifacts"] or evidence["evaluated_artifact"] != quality_receipt["input_artifacts"][0]:
        raise ValueError("checkpoint quality evidence artifact is not the receipt input")
    return evidence


def _validate_profiles(value: Any) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[str]]:
    if not isinstance(value, list) or not value:
        raise ValueError("checkpoint execution_profiles must contain the coarse profile")
    profiles = [validate_video_execution_profile(profile) for profile in value]
    stages = [profile["stage"] for profile in profiles]
    if tuple(stages) not in {("coarse_generation",), ("coarse_generation", "fine_generation")}:
        raise ValueError("checkpoint profiles must be ordered coarse then optional fine")
    if len({profile["request_id"] for profile in profiles}) != len(profiles):
        raise ValueError("checkpoint profiles must use distinct request IDs")
    digests = [canonical_json_sha256(profile) for profile in profiles]
    if len(digests) != len(set(digests)):
        raise ValueError("checkpoint cannot repeat execution profiles")
    return profiles, {profile["stage"]: profile for profile in profiles}, digests


def _validate_profile_references(
    receipts: list[dict[str, Any]], profiles_by_stage: dict[str, dict[str, Any]],
    profile_digests: list[str],
) -> set[str]:
    profile_by_digest = {
        canonical_json_sha256(profile): profile
        for profile in profiles_by_stage.values()
    }
    referenced: set[str] = set()
    for receipt in receipts:
        digest = receipt["execution_profile_sha256"]
        if digest is None:
            continue
        profile = profile_by_digest.get(digest)
        if profile is None or profile["stage"] != receipt["stage"]:
            raise ValueError("checkpoint generation receipt does not reference its matching profile")
        if receipt["input_artifacts"] != list(profile["input_artifacts"].values()):
            raise ValueError("checkpoint generation receipt input does not match its profile")
        referenced.add(digest)
    if not referenced <= set(profile_digests):
        raise ValueError("checkpoint receipt references an unknown profile")
    return referenced


def validate_run_checkpoint(
    checkpoint: Any, *, pipeline_sha256: str | None = None,
) -> dict[str, Any]:
    """Validate and deep-copy one simulator checkpoint.

    This is intentionally stricter than the JSON schema: receipts must form a
    contiguous first-attempt prefix, parent hashes must chain, and terminal
    fields must agree with the checkpoint state.  It never validates or grants
    a real provider/Rust capability.
    """

    if not isinstance(checkpoint, dict) or set(checkpoint) != _CHECKPOINT_FIELDS:
        raise ValueError("simulated run checkpoint fields are incomplete or unexpected")
    if checkpoint.get("schema") != CHECKPOINT_SCHEMA:
        raise ValueError("simulated-video-run-checkpoint/v1 required")
    run_id = _require_id(checkpoint.get("run_id"), "checkpoint run_id")
    stored_pipeline = _require_digest(checkpoint.get("pipeline_sha256"), "checkpoint pipeline_sha256")
    if pipeline_sha256 is not None and stored_pipeline != _require_digest(pipeline_sha256, "pipeline_sha256"):
        raise ValueError("checkpoint pipeline hash does not match the requested pipeline")
    state = checkpoint.get("state")
    if state not in CHECKPOINT_STATES:
        raise ValueError("unsupported simulated checkpoint state")
    next_stage = checkpoint.get("next_stage")
    if state == "running":
        if next_stage not in RUN_STAGES:
            raise ValueError("running checkpoint must name its next stage")
    elif next_stage is not None:
        raise ValueError("terminal checkpoint cannot retain a next stage")
    current_request_id = checkpoint.get("current_request_id")
    if current_request_id is not None:
        _require_id(current_request_id, "checkpoint current_request_id")
        if state != "running" or next_stage not in {"coarse_generation", "fine_generation"}:
            raise ValueError("current request is only valid for a running generation stage")
    receipts = _validate_receipt_prefix(checkpoint.get("receipts"), run_id)
    profiles, profiles_by_stage, profile_digests = _validate_profiles(
        checkpoint.get("execution_profiles"),
    )
    referenced_profiles = _validate_profile_references(
        receipts, profiles_by_stage, profile_digests,
    )
    evidence = _validate_quality_binding(checkpoint.get("quality_evidence"), receipts)
    latest = checkpoint.get("latest_artifact")
    if latest is not None:
        latest = validate_artifact_descriptor(latest)
    if not isinstance(checkpoint.get("cancel_requested"), bool):
        raise ValueError("checkpoint cancel_requested must be boolean")
    if not isinstance(checkpoint.get("submitted"), bool):
        raise ValueError("checkpoint submitted must be boolean")
    if any(receipt["provider_task_id"] is not None for receipt in receipts) and not checkpoint["submitted"]:
        raise ValueError("checkpoint with a provider task must be marked submitted")
    revision = checkpoint.get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
        raise ValueError("checkpoint revision must be a positive integer")

    if state == "running":
        expected_stage = RUN_STAGES[len(receipts)] if len(receipts) < len(RUN_STAGES) else None
        if next_stage != expected_stage:
            raise ValueError("running checkpoint next_stage does not match its receipt prefix")
        if any(receipt["status"] != "succeeded" for receipt in receipts):
            raise ValueError("running checkpoint receipts must all have succeeded")
        if latest is not None:
            raise ValueError("running checkpoint cannot expose a terminal latest artifact")
        if next_stage == "coarse_generation":
            if current_request_id is None:
                raise ValueError("coarse generation checkpoint requires a current request")
        elif next_stage == "fine_generation":
            if evidence is None or evidence["overall_decision"] != "passed":
                raise ValueError("fine generation checkpoint requires passed quality evidence")
            if current_request_id is None:
                if "fine_generation" in profiles_by_stage:
                    raise ValueError("persisted fine profile must carry its current request")
        elif current_request_id is not None:
            raise ValueError("non-generation checkpoint cannot carry a current request")
        if current_request_id is not None:
            profile = profiles_by_stage.get(next_stage)
            if profile is None or profile["request_id"] != current_request_id:
                raise ValueError("checkpoint current request does not match its stage profile")
        if next_stage != "fine_generation" and set(profiles_by_stage) != {"coarse_generation"}:
            raise ValueError("fine profile may only be persisted for fine generation")
        if next_stage == "fine_generation" and len(profiles_by_stage) == 2:
            fine_digest = canonical_json_sha256(profiles_by_stage["fine_generation"])
            if fine_digest in referenced_profiles:
                raise ValueError("running fine profile cannot already have a receipt")
        if evidence is not None and evidence["overall_decision"] != "passed":
            raise ValueError("rejected quality evidence must close the checkpoint")
    elif state == "succeeded":
        if len(receipts) != len(RUN_STAGES) or receipts[-1]["status"] != "succeeded":
            raise ValueError("successful checkpoint requires every stage")
        if evidence is None or evidence["overall_decision"] != "passed" or latest is None:
            raise ValueError("successful checkpoint requires passed evidence and latest artifact")
        if latest != receipts[-1]["output_artifacts"][0]:
            raise ValueError("successful checkpoint latest artifact must be the fine output")
    elif state == "quality_rejected":
        if not receipts or receipts[-1]["stage"] != "quality_assessment" or receipts[-1]["status"] != "succeeded":
            raise ValueError("quality-rejected checkpoint must end at quality assessment")
        if evidence is None or evidence["overall_decision"] != "rejected" or latest is None:
            raise ValueError("quality-rejected checkpoint requires rejected evidence and latest artifact")
        if latest != receipts[-1]["input_artifacts"][0]:
            raise ValueError("quality-rejected checkpoint latest artifact must be evaluated media")
    elif state in {"failed", "cancelled"}:
        if not receipts or receipts[-1]["status"] != state or latest is not None:
            raise ValueError("failed/cancelled checkpoint must end at its terminal receipt")
        if evidence is not None and evidence["overall_decision"] != "passed":
            raise ValueError("rejected quality evidence must close as quality_rejected")
    if state != "running":
        if current_request_id is not None:
            raise ValueError("terminal checkpoint cannot retain a current request")
        if set(profile_digests) != referenced_profiles:
            raise ValueError("terminal checkpoint cannot retain an unreferenced profile")
        # Cancellation is an intent recorded before crossing a provider
        # boundary.  A provider task may win the race and become succeeded or
        # failed before that intent is observed; the terminal task outcome is
        # authoritative, so ``cancel_requested`` is allowed to remain true
        # on those terminal states as well as on ``cancelled``.
    return {
        "schema": CHECKPOINT_SCHEMA,
        "run_id": run_id,
        "pipeline_sha256": stored_pipeline,
        "state": state,
        "next_stage": next_stage,
        "current_request_id": current_request_id,
        "execution_profiles": profiles,
        "receipts": receipts,
        "quality_evidence": evidence,
        "latest_artifact": latest,
        "cancel_requested": checkpoint["cancel_requested"],
        "submitted": checkpoint["submitted"],
        "revision": revision,
    }


def validate_run_checkpoint_transition(previous: Any, candidate: Any) -> dict[str, Any]:
    """Validate one append-only checkpoint revision transition.

    A state file is durable only if callers cannot replace a prior receipt,
    undo a cancellation, or skip from one unfinished stage to another.  This
    function deliberately checks the stored revision separately from ordinary
    checkpoint shape validation.
    """

    previous_checked = validate_run_checkpoint(previous)
    candidate_checked = validate_run_checkpoint(
        candidate, pipeline_sha256=previous_checked["pipeline_sha256"],
    )
    if candidate_checked["run_id"] != previous_checked["run_id"]:
        raise ValueError("checkpoint run_id cannot change across revisions")
    if candidate_checked["revision"] != previous_checked["revision"] + 1:
        raise ValueError("checkpoint revision must advance by one")
    for field in ("cancel_requested", "submitted"):
        if previous_checked[field] and not candidate_checked[field]:
            raise ValueError(f"checkpoint {field} cannot be cleared")
    for field in ("execution_profiles", "receipts"):
        old = previous_checked[field]
        new = candidate_checked[field]
        if len(new) < len(old) or new[:len(old)] != old:
            raise ValueError(f"checkpoint {field} must retain its immutable prefix")
    for field in ("quality_evidence", "latest_artifact"):
        old = previous_checked[field]
        new = candidate_checked[field]
        if old is not None and old != new:
            raise ValueError(f"checkpoint {field} cannot be changed once written")

    previous_state = previous_checked["state"]
    candidate_state = candidate_checked["state"]
    if previous_state != "running":
        raise ValueError("terminal checkpoint cannot be revised")
    previous_stage = previous_checked["next_stage"]
    assert previous_stage in RUN_STAGES
    old_receipt_count = len(previous_checked["receipts"])
    added_receipts = len(candidate_checked["receipts"]) - old_receipt_count
    if candidate_state == "running":
        candidate_stage = candidate_checked["next_stage"]
        assert candidate_stage in RUN_STAGES
        previous_index = RUN_STAGES.index(previous_stage)
        candidate_index = RUN_STAGES.index(candidate_stage)
        if candidate_index == previous_index:
            if added_receipts:
                raise ValueError("checkpoint cannot append a receipt without advancing stage")
            old_request = previous_checked["current_request_id"]
            new_request = candidate_checked["current_request_id"]
            if old_request is not None and new_request != old_request:
                raise ValueError("checkpoint current request cannot change within a stage")
        elif candidate_index == previous_index + 1:
            if added_receipts != 1:
                raise ValueError("checkpoint stage advance requires exactly one receipt")
            if candidate_checked["receipts"][-1]["status"] != "succeeded":
                raise ValueError("checkpoint can only advance after a successful receipt")
            if (candidate_checked["current_request_id"] is not None
                    and candidate_stage != "fine_generation"):
                raise ValueError("only fine generation may persist its next request on stage advance")
        else:
            raise ValueError("checkpoint cannot skip stages")
    else:
        if added_receipts != 1:
            raise ValueError("terminal checkpoint transition requires exactly one receipt")
        final_receipt = candidate_checked["receipts"][-1]
        if final_receipt["stage"] != previous_stage:
            raise ValueError("terminal checkpoint receipt must close the current stage")
        expected_status = "succeeded" if candidate_state == "quality_rejected" else candidate_state
        if final_receipt["status"] != expected_status:
            raise ValueError("terminal checkpoint state does not match its final receipt")
    return candidate_checked


def build_run_checkpoint(
    *, run_id: str, pipeline_sha256: str, state: str, next_stage: str | None,
    current_request_id: str | None, execution_profiles: list[dict[str, Any]],
    receipts: list[dict[str, Any]], quality_evidence: dict[str, Any] | None,
    latest_artifact: dict[str, str] | None, cancel_requested: bool,
    submitted: bool, revision: int,
) -> dict[str, Any]:
    """Build one validated simulator checkpoint."""

    return validate_run_checkpoint({
        "schema": CHECKPOINT_SCHEMA,
        "run_id": run_id,
        "pipeline_sha256": pipeline_sha256,
        "state": state,
        "next_stage": next_stage,
        "current_request_id": current_request_id,
        "execution_profiles": execution_profiles,
        "receipts": receipts,
        "quality_evidence": quality_evidence,
        "latest_artifact": latest_artifact,
        "cancel_requested": cancel_requested,
        "submitted": submitted,
        "revision": revision,
    }, pipeline_sha256=pipeline_sha256)


__all__ = [
    "CHECKPOINT_SCHEMA", "CHECKPOINT_STATES", "build_run_checkpoint", "validate_run_checkpoint",
    "validate_run_checkpoint_transition",
]

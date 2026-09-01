"""Advisory RAT-lite condition paths for video-generation plans.

This module records what a trusted runtime or audited reviewer observed.  It
does not make a provider call, approve a video, or change a pipeline's quality
gate.  In particular, a provider-neutral planning run must use
``not_applicable`` instead of inventing policy, budget, or video-quality facts.
"""
from __future__ import annotations

from copy import deepcopy
import re
from typing import Any

from .scene_constraints import validate_evidence_refs, validate_scene_control_bundle_v2


ADMISSION_SCHEMA = "generation-admission/v1"
ADMISSION_FACTORS = (
    "evidence_available",
    "evidence_used",
    "generation_valid",
    "should_stop_or_escalate",
    "policy_followed",
)
FACTOR_STATES = frozenset({"true", "false", "not_applicable"})
ADMISSION_STATES = FACTOR_STATES
RAT_LITE_FACTORS = ADMISSION_FACTORS
RAT_LITE_STATES = FACTOR_STATES
ADMISSION_FIELDS = frozenset({
    "schema", *ADMISSION_FACTORS, "evidence_refs", "observation_refs", "evaluator",
})
OPTIONAL_FIELDS = frozenset({"reasons"})
_OBSERVATION_REF = re.compile(r"^\S+$")
_OPAQUE_EVIDENCE_REF = re.compile(r"^[^\s#]+#[^\s#]+$")


def _factor_state(value: Any, field: str) -> str:
    if not isinstance(value, str) or value not in FACTOR_STATES:
        raise ValueError(f"{field} must be true, false, or not_applicable")
    return value


def _observation_refs(value: Any) -> dict[str, list[str]]:
    if not isinstance(value, dict) or set(value) != set(ADMISSION_FACTORS):
        raise ValueError("observation_refs must cover every RAT-lite factor")
    normalized: dict[str, list[str]] = {}
    for factor in ADMISSION_FACTORS:
        refs = value[factor]
        if (not isinstance(refs, list)
                or any(not isinstance(ref, str) or not _OBSERVATION_REF.fullmatch(ref)
                       for ref in refs)
                or len(set(refs)) != len(refs)):
            raise ValueError(f"observation_refs.{factor} must be unique non-blank references")
        normalized[factor] = list(refs)
    return normalized


def _evaluator(value: Any) -> dict[str, str]:
    if (not isinstance(value, dict) or set(value) != {"name", "version"}
            or not isinstance(value.get("name"), str) or not value["name"].strip()
            or value["name"] != value["name"].strip()
            or not isinstance(value.get("version"), str) or not value["version"].strip()
            or value["version"] != value["version"].strip()):
        raise ValueError("evaluator requires non-blank name and version")
    return {"name": value["name"], "version": value["version"]}


def _validate_semantics(values: dict[str, str], evidence_refs: list[Any],
                        observation_refs: dict[str, list[str]]) -> None:
    """Enforce condition-path semantics rather than treating empty lists as passes."""
    for factor, state in values.items():
        refs = observation_refs[factor]
        if state == "not_applicable" and refs:
            raise ValueError(f"{factor} cannot retain observations when not_applicable")
        if state != "not_applicable" and not refs:
            raise ValueError(f"{factor} requires an observation reference")
    if values["evidence_available"] == "true":
        if not evidence_refs:
            raise ValueError("evidence_refs are required when evidence is available")
        if values["evidence_used"] == "not_applicable":
            raise ValueError("evidence_used must be measured when evidence is available")
    elif evidence_refs:
        raise ValueError("evidence_refs must be empty when evidence is unavailable")
    elif values["evidence_used"] != "not_applicable":
        raise ValueError("evidence_used is not applicable without available evidence")


def _normalize_evidence_refs(value: Any) -> list[Any]:
    """Accept typed artifact spans and future opaque ``source#chunk`` refs."""
    if not isinstance(value, list):
        raise ValueError("evidence_refs must be a list")
    normalized: list[Any] = []
    for ref in value:
        if isinstance(ref, dict):
            typed = validate_evidence_refs([ref])[0]
            if "story_span" in typed and typed["story_span"] != typed["story_span"].strip():
                raise ValueError("evidence story_span must not have surrounding whitespace")
            normalized.append(typed)
            continue
        if (not isinstance(ref, str) or not ref.strip()
                or any(char.isspace() for char in ref)):
            raise ValueError("evidence_refs must contain typed spans or opaque non-blank references")
        if not _OPAQUE_EVIDENCE_REF.fullmatch(ref):
            raise ValueError("opaque evidence_refs must use source#chunk form")
        normalized.append(ref)
    for index, ref in enumerate(normalized):
        if ref in normalized[:index]:
            raise ValueError("evidence_refs must be unique")
    return normalized


def build_generation_admission(*, evidence_available: str = "not_applicable",
                               evidence_used: str = "not_applicable",
                               generation_valid: str = "not_applicable",
                               should_stop_or_escalate: str = "not_applicable",
                               policy_followed: str = "not_applicable",
                               evidence_refs: list[Any] | None = None,
                               observation_refs: dict[str, list[str]] | None = None,
                               evaluator: dict[str, str] | None = None,
                               reasons: list[str] | None = None) -> dict[str, Any]:
    """Build an advisory RAT-lite record from observed condition-path facts.

    Each non-``not_applicable`` factor needs a stable runtime, validation, or
    audited-human reference.  The returned record is metadata only: callers
    must not use it to alter candidate selection, provider calls, or budgets.
    """
    values = {
        "evidence_available": _factor_state(evidence_available, "evidence_available"),
        "evidence_used": _factor_state(evidence_used, "evidence_used"),
        "generation_valid": _factor_state(generation_valid, "generation_valid"),
        "should_stop_or_escalate": _factor_state(
            should_stop_or_escalate, "should_stop_or_escalate"),
        "policy_followed": _factor_state(policy_followed, "policy_followed"),
    }
    normalized_evidence = _normalize_evidence_refs(
        [] if evidence_refs is None else evidence_refs)
    normalized_observations = _observation_refs(
        {factor: [] for factor in ADMISSION_FACTORS}
        if observation_refs is None else observation_refs)
    normalized_evaluator = _evaluator(
        {"name": "video-agent-planner", "version": "generation-admission/v1"}
        if evaluator is None else evaluator)
    _validate_semantics(values, normalized_evidence, normalized_observations)
    result: dict[str, Any] = {
        "schema": ADMISSION_SCHEMA,
        **values,
        "evidence_refs": normalized_evidence,
        "observation_refs": normalized_observations,
        "evaluator": normalized_evaluator,
    }
    if reasons is not None:
        if (not isinstance(reasons, list)
                or any(not isinstance(reason, str) or not reason.strip()
                       or reason != reason.strip() for reason in reasons)
                or len(set(reasons)) != len(reasons)):
            raise ValueError("reasons must be unique strings without surrounding whitespace")
        result["reasons"] = list(reasons)
    return result


def validate_generation_admission(admission: dict[str, Any]) -> dict[str, Any]:
    """Validate one advisory record before attaching it to a pipeline result."""
    if not isinstance(admission, dict) or admission.get("schema") != ADMISSION_SCHEMA:
        raise ValueError("generation-admission/v1 required")
    if set(admission) not in (set(ADMISSION_FIELDS), set(ADMISSION_FIELDS | OPTIONAL_FIELDS)):
        raise ValueError("generation admission fields are incomplete or unexpected")
    normalized = build_generation_admission(
        evidence_available=admission["evidence_available"],
        evidence_used=admission["evidence_used"],
        generation_valid=admission["generation_valid"],
        should_stop_or_escalate=admission["should_stop_or_escalate"],
        policy_followed=admission["policy_followed"],
        evidence_refs=admission["evidence_refs"],
        observation_refs=admission["observation_refs"],
        evaluator=admission["evaluator"],
        reasons=admission.get("reasons"),
    )
    return deepcopy(normalized)


def admission_from_scene_control(
        bundle: dict[str, Any], *, evidence_available: str = "not_applicable",
        evidence_used: str = "not_applicable",
        generation_valid: str = "not_applicable",
        should_stop_or_escalate: str = "not_applicable",
        policy_followed: str = "not_applicable",
        observation_refs: dict[str, list[str]] | None = None,
        evaluator: dict[str, str] | None = None) -> dict[str, Any]:
    """Build a diagnostic record from explicit v2 scene evidence.

    The scene bundle is validated, but no retrieval/runtime claim is inferred
    by default.  Pass ``evidence_available="true"`` only when a trusted
    caller has established that the referenced scene material was actually
    supplied; usage, validation, stop, and policy states still need their own
    trusted factor-level references.
    """
    checked = validate_scene_control_bundle_v2(bundle)
    _factor_state(evidence_available, "evidence_available")
    required = [entry for entry in checked["evidence"].values() if entry["required"]]
    evidence_refs: list[dict[str, Any]] = []
    if evidence_available == "true":
        for entry in required:
            for ref in entry["evidence_refs"]:
                if ref not in evidence_refs:
                    evidence_refs.append(ref)
    if observation_refs is None:
        observation_refs = {factor: [] for factor in ADMISSION_FACTORS}
        if evidence_available == "true":
            # The deterministic v2 validator is itself an admissible
            # observation reference for this one derived factor.  Other
            # factors remain N/A until a trusted runtime supplies a trace.
            observation_refs["evidence_available"] = [
                "validation://scene-control-bundle/v2"
            ]
    return build_generation_admission(
        evidence_available=evidence_available,
        evidence_used=evidence_used,
        generation_valid=generation_valid,
        should_stop_or_escalate=should_stop_or_escalate,
        policy_followed=policy_followed,
        evidence_refs=evidence_refs,
        observation_refs=observation_refs,
        evaluator=evaluator,
    )

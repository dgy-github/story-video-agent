"""Semantic validation for video-generation pipelines.

The JSON schemas describe the shape of a pipeline, but they cannot express the
relationships that make a coarse-to-fine run safe: stage identifiers must point
at the same request, quality evidence must agree with the quality gate, and a
fine request must only exist after a passing assessment.  This module keeps
those checks pure and side-effect free so execution boundaries can call it
before reserving budget or touching a provider.

It intentionally validates the provider-neutral pipeline only.  It does not
make a provider call, inspect an artifact store, or claim that a Rust
capability/AI model is available.
"""

from __future__ import annotations

import math
import re
from copy import deepcopy
from typing import Any

from .action_units import FIDELITY_THRESHOLDS, FIDELITY_WEIGHTS, HARD_FAILURES
from .admission import validate_generation_admission
from .control_plan import normalize_rust_video_request, validate_pipeline_control_plans
from .providers import SUPPORTED
from .quality import VIDEO_THRESHOLDS, assess_video_quality
from .scene_constraints import assess_scene_control

PIPELINE_SCHEMAS = frozenset({
    "video-generation-pipeline/v1",
    "video-generation-pipeline/v2",
})
_BASE_FIELDS = frozenset({
    "schema", "project_id", "stages", "fine_request", "retry_history",
})
_V1_OPTIONAL_FIELDS = frozenset({
    "generation_admission", "scene_control_bundle", "action_control_bundle",
})
_V2_OPTIONAL_FIELDS = frozenset({"generation_admission", "control_plans"})
_STAGE_FIELDS = (
    frozenset({"stage", "provider", "model", "request"}),
    frozenset({"stage", "source_request_id", "start_seconds", "end_seconds"}),
    frozenset({"stage", "source_request_id", "segments"}),
    frozenset({
        "stage", "source_request_id", "passed", "metrics", "failures",
        "retry_stage", "action_fidelity", "scene_control", "generation_admission",
    }),
)
_QUALITY_REQUIRED_FIELDS = frozenset({
    "stage", "source_request_id", "passed", "metrics", "failures", "retry_stage",
})
_QUALITY_OPTIONAL_FIELDS = frozenset({
    "action_fidelity", "scene_control", "generation_admission",
})
_FINE_FIELDS = frozenset({
    "stage", "provider", "model", "source_request_id", "request",
})
_RETRY_STAGES = frozenset({
    "coarse_generation", "crop", "supplement", "action_translation",
})
_RETRY_ORDER = {
    "coarse_generation": 0,
    "crop": 1,
    "supplement": 2,
    "action_translation": 3,
}
_NON_BLANK = re.compile(r"\S", re.UNICODE)


def _non_blank(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or not _NON_BLANK.search(value):
        raise ValueError(f"{field} must be a non-blank string")
    if any(not char.isprintable() for char in value):
        raise ValueError(f"{field} cannot contain control characters")
    return value


def _number(value: Any, field: str, *, minimum: float | None = None,
            maximum: float | None = None, strict_positive: bool = False) -> float:
    if (not isinstance(value, (int, float)) or isinstance(value, bool)
            or not math.isfinite(value)):
        raise ValueError(f"{field} must be a finite number")
    number = float(value)
    if strict_positive and number <= 0:
        raise ValueError(f"{field} must be positive")
    if minimum is not None and number < minimum:
        raise ValueError(f"{field} is below its minimum")
    if maximum is not None and number > maximum:
        raise ValueError(f"{field} exceeds its maximum")
    return number


def _exact_fields(value: Any, expected: frozenset[str], field: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError(f"{field} has incomplete or unexpected fields")
    return value


def _required_and_optional_fields(
    value: Any, required: frozenset[str], optional: frozenset[str], field: str,
) -> dict[str, Any]:
    if (not isinstance(value, dict) or not required <= set(value)
            or set(value) - (required | optional)):
        raise ValueError(f"{field} has incomplete or unexpected fields")
    return value


def _route(provider: Any, model: Any, field: str) -> None:
    if (not isinstance(provider, str) or not isinstance(model, str)
            or provider not in SUPPORTED or model not in SUPPORTED[provider]):
        raise ValueError(f"{field} provider route is invalid")


def _request(
    value: Any, *, field: str, tier: str, project_id: str,
    require_tier: bool,
) -> dict[str, Any]:
    request = normalize_rust_video_request(value)
    if request.get("generation_tier") is not None and request.get("generation_tier") != tier:
        raise ValueError(f"{field} request generation_tier must be {tier}")
    if require_tier and request.get("generation_tier") != tier:
        raise ValueError(f"{field} request generation_tier must be {tier}")
    if request["project_id"] != project_id:
        raise ValueError(f"{field} request project_id does not match pipeline")
    return request


def _validate_supplements(stage: dict[str, Any]) -> None:
    segments = stage["segments"]
    if not isinstance(segments, list):
        raise ValueError("supplement segments must be a list")
    seen: set[str] = set()
    expected = frozenset({
        "segment_id", "purpose", "duration_seconds", "story_spans", "acceptance",
    })
    for index, segment in enumerate(segments):
        _exact_fields(segment, expected, f"supplement segment {index}")
        segment_id = _non_blank(segment["segment_id"], f"supplement segment {index} segment_id")
        if segment_id in seen:
            raise ValueError("supplement segment_id values must be unique")
        seen.add(segment_id)
        _non_blank(segment["purpose"], f"supplement segment {index} purpose")
        _number(
            segment["duration_seconds"],
            f"supplement segment {index} duration_seconds",
            minimum=0,
            maximum=30,
            strict_positive=True,
        )
        spans = segment["story_spans"]
        if (not isinstance(spans, list)
                or any(not isinstance(span, str) or not span.strip() for span in spans)):
            raise ValueError(f"supplement segment {index} story_spans is invalid")
        for span in spans:
            if any(not char.isprintable() for char in span):
                raise ValueError(f"supplement segment {index} story_spans contains control characters")
        _non_blank(segment["acceptance"], f"supplement segment {index} acceptance")


def _validate_action_assessment(value: Any) -> dict[str, Any]:
    """Check internal consistency of a persisted action-fidelity result.

    The original detector input is intentionally not persisted in a pipeline,
    so this validates all facts that can be recomputed from the result itself:
    metric failures, weighted score, hard-failure vocabulary and retry reason.
    """

    expected_fields = frozenset({
        "passed", "score", "metrics", "failures", "hard_failures",
        "retry_stage", "retry_reason",
    })
    result = _exact_fields(value, expected_fields, "action_fidelity")
    if not isinstance(result["passed"], bool):
        raise ValueError("action_fidelity passed must be boolean")
    metrics = result["metrics"]
    if not isinstance(metrics, dict) or set(metrics) - set(FIDELITY_THRESHOLDS):
        raise ValueError("action_fidelity metrics are invalid")
    normalized: dict[str, float] = {}
    failures: list[dict[str, Any]] = []
    for name, threshold in FIDELITY_THRESHOLDS.items():
        value_for_metric = metrics.get(name)
        if (not isinstance(value_for_metric, (int, float))
                or isinstance(value_for_metric, bool)
                or not math.isfinite(value_for_metric)
                or not 0 <= value_for_metric <= 1):
            failures.append({"metric": name, "reason": "missing_or_invalid"})
            continue
        normalized[name] = float(value_for_metric)
        if value_for_metric < threshold:
            failures.append({
                "metric": name, "reason": "below_threshold",
                "actual": float(value_for_metric),
            })
    if result["metrics"] != normalized:
        raise ValueError("action_fidelity metrics are not normalized")
    if result["failures"] != failures:
        raise ValueError("action_fidelity failures do not match metrics")
    hard = result["hard_failures"]
    if (not isinstance(hard, list)
            or any(not isinstance(item, str) or item not in HARD_FAILURES for item in hard)
            or hard != sorted(set(hard))):
        raise ValueError("action_fidelity hard_failures are invalid")
    expected_passed = not failures and not hard
    if result["passed"] != expected_passed:
        raise ValueError("action_fidelity passed does not match its failures")
    expected_score = round(sum(
        normalized.get(name, 0) * weight
        for name, weight in FIDELITY_WEIGHTS.items()
    ), 4)
    if (not isinstance(result["score"], (int, float)) or isinstance(result["score"], bool)
            or not math.isfinite(result["score"])
            or float(result["score"]) != expected_score):
        raise ValueError("action_fidelity score is inconsistent")
    expected_retry_stage = "action_translation" if not expected_passed else None
    if result["retry_stage"] != expected_retry_stage:
        raise ValueError("action_fidelity retry_stage is inconsistent")
    expected_reason = (
        "hard_invariant" if hard else ("fidelity_threshold" if failures else None)
    )
    if result["retry_reason"] != expected_reason:
        raise ValueError("action_fidelity retry_reason is inconsistent")
    return result


def _expected_retry_stage(*candidates: str | None) -> str | None:
    usable = [candidate for candidate in candidates if candidate is not None]
    return min(usable, key=_RETRY_ORDER.get) if usable else None


def _validate_quality(
    assessment: dict[str, Any], *, scene_bundle: dict[str, Any] | None,
    action_bundle: dict[str, Any] | None, allow_unbound_action_assessment: bool,
) -> None:
    _required_and_optional_fields(
        assessment, _QUALITY_REQUIRED_FIELDS, _QUALITY_OPTIONAL_FIELDS,
        "quality assessment",
    )
    if assessment["stage"] != "quality_assessment":
        raise ValueError("quality assessment stage is invalid")
    if not isinstance(assessment["passed"], bool):
        raise ValueError("quality assessment passed must be boolean")
    metrics = assessment["metrics"]
    if not isinstance(metrics, dict) or set(metrics) - set(VIDEO_THRESHOLDS):
        raise ValueError("quality assessment metrics are invalid")
    base = assess_video_quality(metrics)
    if assessment["metrics"] != base["metrics"]:
        raise ValueError("quality assessment metrics are not normalized")
    if not isinstance(assessment["failures"], list):
        raise ValueError("quality assessment failures must be a list")
    failures = list(base["failures"])
    scene_assessment = None
    if scene_bundle is not None:
        scene_assessment = assess_scene_control(scene_bundle)
        if assessment.get("scene_control") != scene_assessment:
            raise ValueError("quality scene_control does not match its control bundle")
        if not scene_assessment["passed"]:
            failures.append({
                "metric": "scene_control",
                "reason": ",".join(scene_assessment.get("failed_groups", [])),
            })
    elif "scene_control" in assessment:
        raise ValueError("quality scene_control has no corresponding control bundle")

    action_assessment = None
    if action_bundle is not None:
        action_assessment = _validate_action_assessment(assessment.get("action_fidelity"))
        if not action_assessment["passed"]:
            failures.append({
                "metric": "action_fidelity",
                "reason": action_assessment["retry_reason"],
            })
    elif "action_fidelity" in assessment:
        # A v2 action control must have a matching fidelity result.  v1 also
        # permits an action-fidelity result without a structured bundle for
        # custom action units whose skeleton is supplied by another system;
        # validate that self-contained quality result instead of dropping it.
        if not allow_unbound_action_assessment:
            raise ValueError("quality action_fidelity has no corresponding control bundle")
        action_assessment = _validate_action_assessment(assessment.get("action_fidelity"))
        if not action_assessment["passed"]:
            failures.append({
                "metric": "action_fidelity",
                "reason": action_assessment["retry_reason"],
            })

    if assessment["failures"] != failures:
        raise ValueError("quality assessment failures do not match its metrics and controls")
    expected_retry = _expected_retry_stage(
        base["retry_stage"],
        scene_assessment.get("retry_stage") if scene_assessment and not scene_assessment["passed"] else None,
        action_assessment.get("retry_stage") if action_assessment and not action_assessment["passed"] else None,
    )
    if assessment["retry_stage"] != expected_retry:
        raise ValueError("quality assessment retry_stage is inconsistent")
    if assessment["passed"] != (not failures):
        raise ValueError("quality assessment passed does not match failures")


def _validate_admission(pipeline: dict[str, Any], assessment: dict[str, Any]) -> None:
    root = pipeline.get("generation_admission")
    stage = assessment.get("generation_admission")
    if root is not None:
        root = validate_generation_admission(root)
    if stage is not None:
        stage = validate_generation_admission(stage)
    if root is not None and stage is not None and root != stage:
        raise ValueError("pipeline and quality generation_admission records differ")


def validate_video_pipeline(pipeline: Any) -> dict[str, Any]:
    """Validate and deep-copy one complete v1 or v2 generation pipeline.

    This function is deliberately pure.  Call it before a provider submit or
    budget reservation; a ``ValueError`` means no execution side effect should
    have occurred.
    """

    if not isinstance(pipeline, dict):
        raise ValueError("pipeline must be an object")
    schema = pipeline.get("schema")
    if schema not in PIPELINE_SCHEMAS:
        raise ValueError("supported video-generation-pipeline schema required")
    allowed = _BASE_FIELDS | (_V1_OPTIONAL_FIELDS if schema.endswith("/v1") else _V2_OPTIONAL_FIELDS)
    if set(pipeline) - allowed or not _BASE_FIELDS <= set(pipeline):
        raise ValueError("pipeline has incomplete or unexpected fields")

    project_id = _non_blank(pipeline["project_id"], "pipeline project_id")
    stages = pipeline["stages"]
    if not isinstance(stages, list) or len(stages) != 4:
        raise ValueError("pipeline must contain exactly four ordered stages")
    for index, stage in enumerate(stages):
        if index == 3:
            _required_and_optional_fields(
                stage, _QUALITY_REQUIRED_FIELDS, _QUALITY_OPTIONAL_FIELDS,
                f"pipeline stage {index}",
            )
        else:
            _exact_fields(stage, _STAGE_FIELDS[index], f"pipeline stage {index}")

    coarse_stage = stages[0]
    if coarse_stage["stage"] != "coarse_generation":
        raise ValueError("first pipeline stage must be coarse_generation")
    _route(coarse_stage["provider"], coarse_stage["model"], "coarse")
    require_tier = schema.endswith("/v2")
    coarse_request = _request(
        coarse_stage["request"], field="coarse", tier="coarse", project_id=project_id,
        require_tier=require_tier,
    )
    coarse_id = coarse_request["request_id"]

    crop = stages[1]
    if crop["stage"] != "crop" or crop["source_request_id"] != coarse_id:
        raise ValueError("crop stage is not bound to coarse request")
    _non_blank(crop["source_request_id"], "crop source_request_id")
    start = _number(crop["start_seconds"], "crop start_seconds", minimum=0)
    end = _number(crop["end_seconds"], "crop end_seconds", strict_positive=True)
    # The provider-neutral request contract intentionally carries no structured
    # duration.  We can therefore prove ordering here, but must not invent a
    # provider-specific maximum; adapters enforce their own accepted duration
    # after the trusted execution boundary has selected a route.
    if end <= start:
        raise ValueError("crop end_seconds must be greater than start_seconds")

    supplement = stages[2]
    if supplement["stage"] != "supplement" or supplement["source_request_id"] != coarse_id:
        raise ValueError("supplement stage is not bound to coarse request")
    _non_blank(supplement["source_request_id"], "supplement source_request_id")
    _validate_supplements(supplement)

    assessment = stages[3]
    if assessment["source_request_id"] != coarse_id:
        raise ValueError("quality assessment is not bound to coarse request")
    _non_blank(assessment["source_request_id"], "quality source_request_id")

    scene_bundle: dict[str, Any] | None = None
    action_bundle: dict[str, Any] | None = None
    if schema.endswith("/v1"):
        # The v1 schema keeps these historical fields for read compatibility,
        # but a closed Rust v1 request cannot carry them and the simulator has
        # no trustworthy way to enforce an unbound root-level bundle.  Reject
        # instead of silently treating a requested action/scene constraint as
        # advisory metadata during execution.
        if "scene_control_bundle" in pipeline or "action_control_bundle" in pipeline:
            raise ValueError("root-level controls require video-generation-pipeline/v2")
    else:
        plans = validate_pipeline_control_plans(pipeline)
        coarse_plan_controls = plans["coarse_generation"]["controls"]
        scene_bundle = coarse_plan_controls.get("scene_control_bundle")
        action_bundle = coarse_plan_controls.get("action_control_bundle")
        if "fine_generation" in plans:
            fine_controls = plans["fine_generation"]["controls"]
            # A plan hash proves that each request has controls, but it cannot
            # prove a fine-only replacement preserves the constraints whose
            # assessment admitted the run. Until a versioned refinement/
            # re-evaluation contract exists, require the exact same controls.
            if fine_controls != coarse_plan_controls:
                raise ValueError("coarse and fine control plans must carry identical controls")

    fine = pipeline["fine_request"]
    if fine is None:
        fine_request = None
    else:
        _exact_fields(fine, _FINE_FIELDS, "fine_request")
        if fine["stage"] != "fine_generation":
            raise ValueError("fine_request stage must be fine_generation")
        _route(fine["provider"], fine["model"], "fine")
        if fine["source_request_id"] != coarse_id:
            raise ValueError("fine_request is not bound to coarse request")
        _non_blank(fine["source_request_id"], "fine source_request_id")
        fine_request = _request(
            fine["request"], field="fine", tier="fine", project_id=project_id,
            require_tier=require_tier,
        )
        if fine_request["request_id"] == coarse_id:
            raise ValueError("coarse and fine requests must have distinct request IDs")
        # ``source_request_id`` ties the phase graph together, while these
        # two immutable request inputs preserve the subject/story provenance
        # that the quality gate approved. Prompt rewriting is intentionally
        # not compared: the current wire format has no structured prompt
        # derivation field and fine generation legitimately changes duration.
        if fine_request["image_artifact_ref"] != coarse_request["image_artifact_ref"]:
            raise ValueError("fine request image artifact does not match coarse request")
        if fine_request["story_spans"] != coarse_request["story_spans"]:
            raise ValueError("fine request story spans do not match coarse request")

    _validate_quality(
        assessment, scene_bundle=scene_bundle, action_bundle=action_bundle,
        allow_unbound_action_assessment=schema.endswith("/v1"),
    )
    _validate_admission(pipeline, assessment)

    retry_history = pipeline["retry_history"]
    if (not isinstance(retry_history, list)
            or any(item not in _RETRY_STAGES for item in retry_history)
            or len(set(retry_history)) != len(retry_history)):
        raise ValueError("retry_history contains invalid or duplicate stages")
    expected_history = [] if assessment["retry_stage"] is None else [assessment["retry_stage"]]
    if retry_history != expected_history:
        raise ValueError("retry_history does not match quality retry_stage")
    if assessment["passed"] != (fine_request is not None):
        raise ValueError("fine_request must be present if and only if quality passed")

    return deepcopy(pipeline)


__all__ = ["PIPELINE_SCHEMAS", "validate_video_pipeline"]

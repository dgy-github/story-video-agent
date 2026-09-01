from __future__ import annotations

import re
from typing import Any

VIDEO_THRESHOLDS = {
    "story_alignment": 0.80,
    "identity_consistency": 0.85,
    "motion_quality": 0.80,
    "continuity": 0.80,
    "artifact_free": 0.85,
}
_OBSERVATION_REF = re.compile(r"^\S+$")


def assess_video_quality(metrics: dict[str, Any] | None) -> dict[str, Any]:
    """Fail closed unless every required normalized metric clears its threshold."""
    supplied = dict(metrics or {})
    failures: list[dict[str, Any]] = []
    normalized: dict[str, float] = {}
    for name, threshold in VIDEO_THRESHOLDS.items():
        value = supplied.get(name)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= 1:
            failures.append({"metric": name, "reason": "missing_or_invalid", "threshold": threshold})
            continue
        normalized[name] = float(value)
        if value < threshold:
            failures.append({"metric": name, "reason": "below_threshold", "threshold": threshold,
                             "actual": float(value)})
    retry_stage = None
    if failures:
        failed_names = {failure["metric"] for failure in failures}
        # Repair the earliest stage capable of addressing the defect. This keeps
        # the plan deterministic and prevents spending on fine generation when
        # identity or continuity is already broken in the coarse candidate.
        if failed_names & {"identity_consistency", "continuity"}:
            retry_stage = "coarse_generation"
        elif "story_alignment" in failed_names:
            retry_stage = "crop"
        else:
            retry_stage = "supplement"
    return {"passed": not failures, "metrics": normalized, "failures": failures,
            "retry_stage": retry_stage}


def quality_to_admission_factor(assessment: dict[str, Any], *,
                                observation_ref: str | None = None) -> dict[str, Any]:
    """Translate a trusted quality assessment into one RAT-lite observation.

    Without a stable originating-run reference this remains
    ``not_applicable``: a local planning calculation is not proof that a
    generated artifact passed review.  The helper is intentionally advisory
    and never changes the quality gate itself.
    """
    if not isinstance(assessment, dict) or not isinstance(assessment.get("passed"), bool):
        raise ValueError("quality assessment must contain a boolean passed field")
    if observation_ref is None:
        return {"state": "not_applicable", "observation_refs": []}
    if (not isinstance(observation_ref, str)
            or not _OBSERVATION_REF.fullmatch(observation_ref)):
        raise ValueError("observation_ref must be a non-blank reference")
    return {"state": "true" if assessment["passed"] else "false",
            "observation_refs": [observation_ref]}

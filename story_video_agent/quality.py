from __future__ import annotations

from typing import Any

VIDEO_THRESHOLDS = {
    "story_alignment": 0.80,
    "identity_consistency": 0.85,
    "motion_quality": 0.80,
    "continuity": 0.80,
    "artifact_free": 0.85,
}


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

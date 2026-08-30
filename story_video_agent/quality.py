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
    return {"passed": not failures, "metrics": normalized, "failures": failures,
            "retry_stage": None if not failures else "supplement"}

"""Strict source-bound motion-track v1 builder and validator.

This module models extracted motion as evidence, not as a detector.  It
deliberately has a closed shape so a future Rust capability can reject an
unbound artifact, ambiguous coordinate convention, or implausible frame/time
mapping before using the track to constrain a video-generation request.
"""

from __future__ import annotations

from copy import deepcopy
import math
import re
from typing import Any


MOTION_TRACK_SCHEMA = "motion-track/v1"
TRACK_KINDS = frozenset({"actor_joint", "object", "camera"})
DEFAULT_COORDINATE_SPACE = {
    "dimensions": 2,
    "x_axis": "right",
    "y_axis": "down",
    "origin": "top_left",
    "units": "normalized_image",
}
DEFAULT_RESAMPLING = {
    "method": "linear",
    "visibility_policy": "nearest",
    "time_mapping": "relative_progress",
}

_TOP_LEVEL_FIELDS = frozenset(
    {"schema", "source", "render", "coordinate_space", "resampling", "extractor", "tracks"}
)
_TIMING_FIELDS = frozenset(
    {"start_seconds", "end_seconds", "frame_rate", "frame_count"}
)
_ARTIFACT_REF = re.compile(r"^artifact://sha256/([0-9a-f]{64})$", re.ASCII)
_SAFE_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}$", re.ASCII)
_EPSILON = 1e-6
_FRAME_MAPPING_TOLERANCE = 0.51


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _require_number(value: Any, field: str, *, minimum: float | None = None,
                    maximum: float | None = None) -> float:
    if not _is_number(value):
        raise ValueError(f"{field} must be a finite number")
    number = float(value)
    if minimum is not None and number < minimum:
        raise ValueError(f"{field} must be at least {minimum}")
    if maximum is not None and number > maximum:
        raise ValueError(f"{field} must be at most {maximum}")
    return number


def _require_identifier(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _SAFE_IDENTIFIER.fullmatch(value):
        raise ValueError(f"{field} must be a non-empty safe identifier")
    return value


def _require_label(value: Any, field: str) -> str:
    if (not isinstance(value, str) or not value.strip() or value != value.strip()
            or len(value) > 128):
        raise ValueError(f"{field} must be a trimmed non-empty string up to 128 characters")
    return value


def _duration(timing: dict[str, Any]) -> float:
    return float(timing["end_seconds"]) - float(timing["start_seconds"])


def _validate_timing(value: Any, field: str) -> dict[str, Any]:
    """Validate a half-open video interval and its frame count.

    The interval is ``[start_seconds, end_seconds)``.  Frame zero therefore
    maps to ``start_seconds`` and a timing record may differ from its nominal
    ``duration * frame_rate`` by at most one frame to accommodate common
    23.976/29.97-style container rounding without accepting a bad frame map.
    """

    if not isinstance(value, dict) or set(value) != _TIMING_FIELDS:
        raise ValueError(f"{field} timing has incomplete or unexpected fields")
    start = _require_number(value.get("start_seconds"), f"{field}.start_seconds", minimum=0)
    end = _require_number(value.get("end_seconds"), f"{field}.end_seconds", minimum=0)
    rate = _require_number(value.get("frame_rate"), f"{field}.frame_rate", minimum=1, maximum=240)
    count = value.get("frame_count")
    if not isinstance(count, int) or isinstance(count, bool) or not 2 <= count <= 1_000_000:
        raise ValueError(f"{field}.frame_count must be an integer between 2 and 1000000")
    if end <= start:
        raise ValueError(f"{field} timing must have a positive duration")
    if abs(count - ((end - start) * rate)) > 1 + _EPSILON:
        raise ValueError(f"{field} frame_count is inconsistent with duration and frame_rate")
    return deepcopy(value)


def _validate_source(value: Any) -> dict[str, Any]:
    expected = {"artifact_ref", "sha256", *_TIMING_FIELDS}
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError("source has incomplete or unexpected fields")
    artifact_ref = value.get("artifact_ref")
    match = _ARTIFACT_REF.fullmatch(artifact_ref) if isinstance(artifact_ref, str) else None
    if match is None:
        raise ValueError("source.artifact_ref must be a lowercase SHA-256 artifact reference")
    digest = value.get("sha256")
    if not isinstance(digest, str) or match.group(1) != digest:
        raise ValueError("source.sha256 must exactly match source.artifact_ref")
    timing = _validate_timing(
        {name: value[name] for name in _TIMING_FIELDS}, "source"
    )
    return {"artifact_ref": artifact_ref, "sha256": digest, **timing}


def _validate_render(value: Any) -> dict[str, Any]:
    return _validate_timing(value, "render")


def _validate_coordinate_space(value: Any) -> dict[str, Any]:
    if value != DEFAULT_COORDINATE_SPACE:
        raise ValueError("motion-track/v1 requires normalized top-left 2D image coordinates")
    return deepcopy(DEFAULT_COORDINATE_SPACE)


def _validate_resampling(value: Any) -> dict[str, Any]:
    """Keep interpolation and source/render alignment explicit and closed.

    v1 represents positions with linear interpolation, chooses visibility from
    the nearest source observation, and maps source/render positions by their
    relative progress through the paired clip intervals.  New algorithms need
    a new contract version rather than silently changing track semantics.
    """

    if value != DEFAULT_RESAMPLING:
        raise ValueError("motion-track/v1 requires the defined resampling semantics")
    return deepcopy(DEFAULT_RESAMPLING)


def _validate_extractor(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or set(value) != {"name", "version"}:
        raise ValueError("extractor has incomplete or unexpected fields")
    return {
        "name": _require_label(value.get("name"), "extractor.name"),
        "version": _require_label(value.get("version"), "extractor.version"),
    }


def _validate_sample(value: Any, source: dict[str, Any], render: dict[str, Any],
                     track_id: str, index: int) -> dict[str, Any]:
    expected = {
        "source_time_seconds",
        "render_time_seconds",
        "source_frame",
        "render_frame",
        "x",
        "y",
        "visibility",
        "confidence",
    }
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError(f"track {track_id} sample {index} has incomplete or unexpected fields")
    source_time = _require_number(value.get("source_time_seconds"), "sample.source_time_seconds")
    render_time = _require_number(value.get("render_time_seconds"), "sample.render_time_seconds")
    source_frame = value.get("source_frame")
    render_frame = value.get("render_frame")
    if (not isinstance(source_frame, int) or isinstance(source_frame, bool)
            or not 0 <= source_frame < source["frame_count"]):
        raise ValueError("sample.source_frame is outside the source frame range")
    if (not isinstance(render_frame, int) or isinstance(render_frame, bool)
            or not 0 <= render_frame < render["frame_count"]):
        raise ValueError("sample.render_frame is outside the render frame range")
    for time, timing, name in (
        (source_time, source, "source"),
        (render_time, render, "render"),
    ):
        if not timing["start_seconds"] <= time < timing["end_seconds"]:
            raise ValueError(f"sample.{name}_time_seconds is outside its half-open duration")
    for coordinate in ("x", "y", "visibility", "confidence"):
        _require_number(value.get(coordinate), f"sample.{coordinate}", minimum=0, maximum=1)

    _validate_frame_time(source_time, source_frame, source, "source")
    _validate_frame_time(render_time, render_frame, render, "render")
    source_progress = (source_time - source["start_seconds"]) / _duration(source)
    render_progress = (render_time - render["start_seconds"]) / _duration(render)
    progress_tolerance = max(1 / source["frame_count"], 1 / render["frame_count"])
    if abs(source_progress - render_progress) > progress_tolerance + _EPSILON:
        raise ValueError("sample source/render timing is not a reasonable temporal mapping")
    return deepcopy(value)


def _validate_frame_time(time: float, frame: int, timing: dict[str, Any], label: str) -> None:
    expected_time = timing["start_seconds"] + frame / timing["frame_rate"]
    if abs(time - expected_time) * timing["frame_rate"] > _FRAME_MAPPING_TOLERANCE + _EPSILON:
        raise ValueError(f"sample.{label}_frame does not map to sample.{label}_time_seconds")


def _validate_quality(value: Any, samples: list[dict[str, Any]], track_id: str) -> dict[str, Any]:
    expected = {
        "sample_count",
        "visible_sample_count",
        "mean_confidence",
        "minimum_confidence",
    }
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError(f"track {track_id} quality has incomplete or unexpected fields")
    count = value.get("sample_count")
    visible_count = value.get("visible_sample_count")
    if (not isinstance(count, int) or isinstance(count, bool) or count != len(samples)
            or not isinstance(visible_count, int) or isinstance(visible_count, bool)
            or not 1 <= visible_count <= count):
        raise ValueError(f"track {track_id} quality sample counts are inconsistent")
    mean = _require_number(value.get("mean_confidence"), "quality.mean_confidence", minimum=0, maximum=1)
    minimum = _require_number(value.get("minimum_confidence"), "quality.minimum_confidence", minimum=0, maximum=1)
    expected_visible = sum(sample["visibility"] >= 0.5 for sample in samples)
    expected_mean = sum(sample["confidence"] for sample in samples) / len(samples)
    expected_minimum = min(sample["confidence"] for sample in samples)
    if (visible_count != expected_visible or expected_mean <= 0
            or abs(mean - expected_mean) > _EPSILON
            or abs(minimum - expected_minimum) > _EPSILON):
        raise ValueError(f"track {track_id} quality does not match its samples")
    return deepcopy(value)


def _validate_track(value: Any, source: dict[str, Any], render: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("track must be an object")
    kind = value.get("kind")
    if kind not in TRACK_KINDS:
        raise ValueError("track.kind must be actor_joint, object, or camera")
    expected = {"track_id", "kind", "subject_id", "samples", "quality"}
    if kind == "actor_joint":
        expected.add("joint_name")
    if set(value) != expected:
        raise ValueError("track has incomplete or unexpected fields")
    track_id = _require_identifier(value.get("track_id"), "track.track_id")
    subject_id = _require_identifier(value.get("subject_id"), "track.subject_id")
    result: dict[str, Any] = {
        "track_id": track_id,
        "kind": kind,
        "subject_id": subject_id,
    }
    if kind == "actor_joint":
        result["joint_name"] = _require_identifier(value.get("joint_name"), "track.joint_name")
    samples = value.get("samples")
    if not isinstance(samples, list) or len(samples) < 2:
        raise ValueError(f"track {track_id} requires at least two samples")
    normalized_samples: list[dict[str, Any]] = []
    previous_source_time: float | None = None
    previous_render_time: float | None = None
    previous_source_frame: int | None = None
    previous_render_frame: int | None = None
    for index, sample in enumerate(samples):
        checked = _validate_sample(sample, source, render, track_id, index)
        if (previous_source_time is not None
                and (checked["source_time_seconds"] <= previous_source_time
                     or checked["render_time_seconds"] <= previous_render_time
                     or checked["source_frame"] <= previous_source_frame
                     or checked["render_frame"] <= previous_render_frame)):
            raise ValueError(f"track {track_id} samples must have strictly increasing times and frames")
        normalized_samples.append(checked)
        previous_source_time = checked["source_time_seconds"]
        previous_render_time = checked["render_time_seconds"]
        previous_source_frame = checked["source_frame"]
        previous_render_frame = checked["render_frame"]
    result["samples"] = normalized_samples
    result["quality"] = _validate_quality(value.get("quality"), normalized_samples, track_id)
    return result


def _validate_duration_preservation(source: dict[str, Any], render: dict[str, Any]) -> None:
    allowed_drift = max(1 / source["frame_rate"], 1 / render["frame_rate"])
    if abs(_duration(source) - _duration(render)) > allowed_drift + _EPSILON:
        raise ValueError("source and render durations must agree within one frame")


def validate_motion_track(track: dict[str, Any]) -> dict[str, Any]:
    """Validate and deep-copy a closed ``motion-track/v1`` object.

    Validation is deliberately stricter than the JSON schema: it proves that
    the source digest belongs to the artifact reference, track identifiers are
    unique, every paired source/render sample is ordered and frame-aligned,
    and advertised track-quality aggregates equal the raw observations.
    """

    if not isinstance(track, dict) or set(track) != _TOP_LEVEL_FIELDS:
        raise ValueError("motion track has incomplete or unexpected fields")
    if track.get("schema") != MOTION_TRACK_SCHEMA:
        raise ValueError("motion-track/v1 required")
    source = _validate_source(track.get("source"))
    render = _validate_render(track.get("render"))
    _validate_duration_preservation(source, render)
    coordinate_space = _validate_coordinate_space(track.get("coordinate_space"))
    resampling = _validate_resampling(track.get("resampling"))
    extractor = _validate_extractor(track.get("extractor"))
    tracks = track.get("tracks")
    if not isinstance(tracks, list) or not tracks:
        raise ValueError("motion track requires at least one track")
    normalized_tracks: list[dict[str, Any]] = []
    track_ids: set[str] = set()
    for entry in tracks:
        normalized = _validate_track(entry, source, render)
        if normalized["track_id"] in track_ids:
            raise ValueError("motion track ids must be unique")
        track_ids.add(normalized["track_id"])
        normalized_tracks.append(normalized)
    return {
        "schema": MOTION_TRACK_SCHEMA,
        "source": source,
        "render": render,
        "coordinate_space": coordinate_space,
        "resampling": resampling,
        "extractor": extractor,
        "tracks": normalized_tracks,
    }


def _copy_timing_input(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != _TIMING_FIELDS:
        raise ValueError(f"{field} must contain exactly {_TIMING_FIELDS}")
    return deepcopy(value)


def build_motion_track(*, source_artifact_ref: str, source_sha256: str,
                       source_timing: dict[str, Any], render_timing: dict[str, Any],
                       tracks: list[dict[str, Any]], extractor_name: str,
                       extractor_version: str,
                       coordinate_space: dict[str, Any] | None = None,
                       resampling: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build one source-bound motion-track artifact and validate it eagerly.

    ``source_timing`` and ``render_timing`` use the half-open timing fields
    ``start_seconds``, ``end_seconds``, ``frame_rate`` and ``frame_count``.
    The builder only packages externally extracted observations; it does not
    invoke pose, object, camera, or quality models.
    """

    source = {
        "artifact_ref": source_artifact_ref,
        "sha256": source_sha256,
        **_copy_timing_input(source_timing, "source_timing"),
    }
    result = {
        "schema": MOTION_TRACK_SCHEMA,
        "source": source,
        "render": _copy_timing_input(render_timing, "render_timing"),
        "coordinate_space": (
            deepcopy(DEFAULT_COORDINATE_SPACE)
            if coordinate_space is None
            else deepcopy(coordinate_space)
        ),
        "resampling": (
            deepcopy(DEFAULT_RESAMPLING)
            if resampling is None
            else deepcopy(resampling)
        ),
        "extractor": {"name": extractor_name, "version": extractor_version},
        "tracks": deepcopy(tracks),
    }
    return validate_motion_track(result)


__all__ = [
    "MOTION_TRACK_SCHEMA",
    "TRACK_KINDS",
    "DEFAULT_COORDINATE_SPACE",
    "DEFAULT_RESAMPLING",
    "build_motion_track",
    "validate_motion_track",
]

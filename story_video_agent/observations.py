"""Adapters for model observations into provider-neutral scene constraints.

The normalizers in this module deliberately do not run a detector.  They do,
however, turn detector-shaped payloads into the concrete tracks consumed by
``scene-control-bundle/v2``.  This keeps the model/runtime boundary explicit:
the detector is external, while interpretation and fail-closed validation are
deterministic and testable here.
"""
from __future__ import annotations
import math
from typing import Any

from .scene_constraints import build_scene_control_bundle, validate_evidence_refs

SUPPORTED_SOURCES = {"mediapipe", "openpose", "yolo", "bytetrack", "insightface", "whisper", "manual"}
SOURCE_BY_KIND = {
    "pose": {"mediapipe", "openpose", "manual"},
    "object": {"yolo", "manual"},
    "occlusion": {"bytetrack", "manual"},
    "face": {"insightface", "manual"},
    "asr": {"whisper", "manual"},
}

def _source(payload: dict[str, Any], kind: str) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("schema") != f"{kind}-observation/v1":
        raise ValueError(f"{kind}-observation/v1 required")
    source = payload.get("source", "manual")
    if source not in SUPPORTED_SOURCES or source not in SOURCE_BY_KIND[kind]:
        raise ValueError(f"unsupported {kind} observation source")
    confidence = payload.get("confidence")
    if confidence is not None and (not isinstance(confidence, (int, float)) or isinstance(confidence, bool)
                                   or not math.isfinite(confidence) or not 0 <= confidence <= 1):
        raise ValueError("observation confidence must be between 0 and 1")
    return {"source": source, "confidence": confidence, "data": payload.get("data", []),
            "evidence_refs": validate_evidence_refs(payload.get("evidence_refs", []))}

def normalize_pose_observation(payload: dict[str, Any]) -> dict[str, Any]:
    result = _source(payload, "pose")
    frames = result["data"]
    if not isinstance(frames, list): raise ValueError("pose frames must be a list")
    for frame in frames:
        if not isinstance(frame, dict) or not isinstance(frame.get("joints"), dict): raise ValueError("invalid pose frame")
    return result

def normalize_object_observation(payload: dict[str, Any]) -> dict[str, Any]:
    result = _source(payload, "object")
    if not isinstance(result["data"], list) or any(not isinstance(item, dict) or not item.get("object_id") for item in result["data"]):
        raise ValueError("invalid object observations")
    return result

def normalize_occlusion_observation(payload: dict[str, Any]) -> dict[str, Any]:
    result = _source(payload, "occlusion")
    if not isinstance(result["data"], list) or any(not isinstance(frame, dict) for frame in result["data"]):
        raise ValueError("invalid occlusion observations")
    return result

def normalize_face_observation(payload: dict[str, Any]) -> dict[str, Any]:
    result = _source(payload, "face")
    if not isinstance(result["data"], list) or any(not isinstance(event, dict) for event in result["data"]):
        raise ValueError("invalid face observations")
    return result

def normalize_asr_observation(payload: dict[str, Any]) -> dict[str, Any]:
    result = _source(payload, "asr")
    segments = result["data"]
    if not isinstance(segments, list): raise ValueError("ASR segments must be a list")
    for segment in segments:
        if not isinstance(segment, dict) or not isinstance(segment.get("start_seconds"), (int, float)) or not isinstance(segment.get("end_seconds"), (int, float)) or segment["end_seconds"] <= segment["start_seconds"]:
            raise ValueError("invalid ASR segment")
    return result

def observations_to_scene_inputs(*, pose: dict[str, Any], objects: dict[str, Any], occlusion: dict[str, Any], face: dict[str, Any], asr: dict[str, Any]) -> dict[str, Any]:
    """Validate and retain model provenance without invoking any model."""
    return {"pose": normalize_pose_observation(pose), "objects": normalize_object_observation(objects),
            "occlusion": normalize_occlusion_observation(occlusion), "face": normalize_face_observation(face),
            "asr": normalize_asr_observation(asr)}


def _point(value: Any) -> tuple[float, float] | None:
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        x, y = value[0], value[1]
    elif isinstance(value, dict):
        x, y = value.get("x"), value.get("y")
    else:
        return None
    if any(not isinstance(item, (int, float)) or isinstance(item, bool) or not math.isfinite(item)
           for item in (x, y)):
        return None
    return float(x), float(y)


def _track_from_pose(frames: list[dict[str, Any]]) -> tuple[list[dict[str, float]], list[dict[str, float]]]:
    camera, actor = [], []
    previous_time = -1.0
    for frame in frames:
        time = frame.get("time_seconds")
        if (not isinstance(time, (int, float)) or isinstance(time, bool) or not math.isfinite(time)
                or not 0 <= time <= 5 or time <= previous_time):
            raise ValueError("pose frames require strictly ordered times from 0 to 5 seconds")
        previous_time = float(time)
        joints = frame.get("joints", {})
        if not isinstance(joints, dict):
            raise ValueError("pose frame joints must be an object")
        hips = [_point(joints.get(name)) for name in ("hip_l", "hip_r")]
        hips = [point for point in hips if point is not None]
        root = _point(joints.get("hip"))
        if root is None and hips:
            root = (sum(point[0] for point in hips) / len(hips), sum(point[1] for point in hips) / len(hips))
        if root is None:
            for name in ("pelvis", "shoulder_l", "head"):
                root = _point(joints.get(name))
                if root is not None:
                    break
        if root is None:
            raise ValueError("pose frame has no usable actor root")
        camera_point = _point(frame.get("camera")) or (0.0, 0.0)
        actor.append({"x": root[0], "y": root[1], "time_seconds": float(time)})
        camera.append({"x": camera_point[0], "y": camera_point[1], "time_seconds": float(time)})
    if not actor:
        raise ValueError("pose observation requires at least one frame")
    return camera, actor


def _event_list(items: list[dict[str, Any]], *, nested_key: str | None = None) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for item in items:
        if nested_key and isinstance(item.get(nested_key), list):
            events.extend(event for event in item[nested_key] if isinstance(event, dict))
        elif item.get("event"):
            events.append(item)
    return events


def observations_to_scene_bundle(*, pose: dict[str, Any], objects: dict[str, Any],
                                 occlusion: dict[str, Any], face: dict[str, Any], asr: dict[str, Any],
                                 previous_shot: dict[str, Any] | None = None,
                                 current_shot: dict[str, Any] | None = None,
                                 scene_requirements: dict[str, str] | None = None) -> dict[str, Any]:
    """Interpret normalized detector payloads as a validated scene-control bundle.

    Object payloads may carry ownership events directly (``event``/``actor``)
    or in an ``events`` list.  Pose roots are derived from hip/pelvis joints;
    an optional per-frame ``camera`` point is kept separate from actor motion.
    No payload is treated as a successful generation or quality assessment.
    ``scene_requirements`` is mandatory so an empty detector payload cannot be
    mistaken for a passing constraint; each group must be declared ``required``
    or ``not_applicable`` in the returned v2 bundle.
    """
    if scene_requirements is None:
        raise ValueError("scene_requirements must explicitly declare applicable constraints")
    inputs = observations_to_scene_inputs(pose=pose, objects=objects, occlusion=occlusion,
                                          face=face, asr=asr)
    camera, actor = _track_from_pose(inputs["pose"]["data"])
    object_items = inputs["objects"]["data"]
    ownership_events = _event_list(object_items, nested_key="events")
    interaction_events = _event_list(inputs["pose"]["data"], nested_key="interactions")
    interaction_events.extend(_event_list(object_items, nested_key="interactions"))
    provenance = {name: {"source": payload["source"], "confidence": payload["confidence"],
                         "sample_count": len(payload["data"]),
                         "evidence_refs": payload["evidence_refs"]}
                  for name, payload in inputs.items()}
    return build_scene_control_bundle(
        camera=camera, actor=actor, ownership_events=ownership_events,
        interaction_events=interaction_events, occlusion_track=inputs["occlusion"]["data"],
        previous_shot=previous_shot or {}, current_shot=current_shot or {},
        dialogue_events=inputs["asr"]["data"], face_events=inputs["face"]["data"],
        observation_provenance=provenance,
        requirements=scene_requirements,
    )

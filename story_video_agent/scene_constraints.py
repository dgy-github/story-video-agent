"""Deterministic scene-level constraints for video-to-video translation."""
from __future__ import annotations
from copy import deepcopy
from dataclasses import dataclass
import math
from typing import Any


def separate_camera_and_actor(camera: list[dict[str, float]], actor: list[dict[str, float]]) -> dict[str, Any]:
    if (not isinstance(camera, list) or not isinstance(actor, list)
            or len(camera) != len(actor) or not camera):
        raise ValueError("camera and actor tracks must align")
    world = []
    for camera_point, actor_point in zip(camera, actor):
        if not isinstance(camera_point, dict) or not isinstance(actor_point, dict):
            raise ValueError("camera and actor track points must be objects")
        for point in (camera_point, actor_point):
            if any(not isinstance(point.get(axis), (int, float)) or isinstance(point.get(axis), bool)
                   or not math.isfinite(point.get(axis)) for axis in ("x", "y")):
                raise ValueError("camera and actor coordinates must be finite numbers")
        point = {"x": actor_point["x"] + camera_point["x"],
                 "y": actor_point["y"] + camera_point["y"]}
        camera_time, actor_time = camera_point.get("time_seconds"), actor_point.get("time_seconds")
        if (camera_time is None) != (actor_time is None) or (camera_time is not None and camera_time != actor_time):
            raise ValueError("camera and actor times must align")
        if camera_time is not None:
            point["time_seconds"] = camera_time
        world.append(point)
    return {"camera_track": list(camera), "actor_track": list(actor), "world_track": world,
            "invariant": "world = actor + camera"}


@dataclass
class OwnershipState:
    owner: str | None = None
    attached: bool = False

    def apply(self, event: str, actor: str, object_id: str) -> None:
        if event == "contact":
            if self.owner is not None and self.owner != actor: raise ValueError("object already owned")
            self.owner, self.attached = actor, False
        elif event == "grasp":
            if self.owner != actor: raise ValueError("grasp requires contact by actor")
            self.attached = True
        elif event == "transfer":
            if not self.attached or self.owner == actor: raise ValueError("transfer requires another attached owner")
            self.owner = actor
        elif event == "release":
            if self.owner != actor: raise ValueError("release requires current owner")
            self.owner, self.attached = None, False
        else: raise ValueError("unknown ownership event")


def validate_ownership_events(events: list[dict[str, str]]) -> dict[str, Any]:
    if not isinstance(events, list):
        raise ValueError("ownership events must be a list")
    states: dict[str, OwnershipState] = {}
    for event in events:
        if not isinstance(event, dict):
            raise ValueError("ownership event must be an object")
        object_id, actor = event.get("object_id"), event.get("actor")
        if not object_id or not actor: raise ValueError("ownership event requires object_id and actor")
        state = states.setdefault(object_id, OwnershipState())
        state.apply(event.get("event", ""), actor, object_id)
    return {"objects": {key: {"owner": value.owner, "attached": value.attached} for key, value in states.items()}, "passed": True}


def assess_interaction_causality(events: list[dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(events, list) or any(not isinstance(event, dict) for event in events):
        raise ValueError("interaction events must be objects")
    violations = []
    for previous, current in zip(events, events[1:]):
        if current.get("response_to") and current["response_to"] != previous.get("event_id"):
            violations.append("response_without_cause")
        if current.get("time_seconds", 0) < previous.get("time_seconds", 0): violations.append("time_reversed")
    return {"passed": not violations, "violations": sorted(set(violations))}


def validate_occlusion_identity(track: list[dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(track, list) or any(not isinstance(frame, dict) for frame in track):
        raise ValueError("occlusion track must be a list of objects")
    seen: set[str] = set(); violations = []
    for frame in track:
        if not isinstance(frame.get("people", []), list):
            raise ValueError("occlusion people must be a list")
        for person in frame.get("people", []):
            if not isinstance(person, dict):
                raise ValueError("occlusion person must be an object")
            person_id = person.get("id")
            if not person_id: violations.append("missing_identity")
            elif person_id in seen and person.get("identity_confidence", 1) < .5: violations.append("identity_swap_risk")
            seen.add(person_id)
    return {"passed": not violations, "violations": sorted(set(violations))}


def validate_cross_shot_continuity(previous: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(previous, dict) or not isinstance(current, dict):
        raise ValueError("shot continuity inputs must be objects")
    violations = []
    if previous.get("facing_direction") and current.get("facing_direction") and previous["facing_direction"] != current["facing_direction"]:
        violations.append("facing_direction_changed")
    if set(previous.get("carried_objects", [])) != set(current.get("carried_objects", [])):
        violations.append("carried_object_disappeared")
    if previous.get("lighting_state") and current.get("lighting_state") and previous["lighting_state"] != current["lighting_state"]:
        violations.append("lighting_state_changed")
    return {"passed": not violations, "violations": violations}


def validate_dialogue_timeline(events: list[dict[str, Any]], duration: float = 5.0) -> dict[str, Any]:
    if not isinstance(events, list) or not isinstance(duration, (int, float)) or isinstance(duration, bool) or not math.isfinite(duration) or duration <= 0:
        raise ValueError("dialogue timeline is invalid")
    violations = []
    last_end = 0.0
    for event in events:
        if not isinstance(event, dict):
            violations.append("invalid_dialogue_interval")
            continue
        start, end = event.get("start_seconds"), event.get("end_seconds")
        if not isinstance(start, (int, float)) or not isinstance(end, (int, float)) or start < last_end or end <= start or end > duration:
            violations.append("invalid_dialogue_interval")
        if not str(event.get("speaker", "")).strip(): violations.append("missing_speaker")
        last_end = end if isinstance(end, (int, float)) else last_end
    return {"passed": not violations, "violations": sorted(set(violations))}


def validate_face_timeline(events: list[dict[str, Any]], duration: float = 5.0) -> dict[str, Any]:
    if not isinstance(events, list) or not isinstance(duration, (int, float)) or isinstance(duration, bool) or not math.isfinite(duration) or duration <= 0:
        raise ValueError("face timeline is invalid")
    allowed = {"gaze", "blink", "nod", "shake", "mouth_open", "mouth_close", "expression"}
    violations = []
    for event in events:
        if not isinstance(event, dict):
            violations.append("invalid_face_event")
            continue
        time, kind = event.get("time_seconds"), event.get("kind")
        if not isinstance(time, (int, float)) or not 0 <= time <= duration: violations.append("face_event_out_of_range")
        if kind not in allowed: violations.append("unknown_face_event")
    times = [e.get("time_seconds") for e in events if isinstance(e.get("time_seconds"), (int, float))]
    if times != sorted(times): violations.append("face_events_out_of_order")
    return {"passed": not violations, "violations": sorted(set(violations))}


def build_scene_control_bundle(*, camera: list[dict[str, float]], actor: list[dict[str, float]],
                               ownership_events: list[dict[str, str]], interaction_events: list[dict[str, Any]],
                               occlusion_track: list[dict[str, Any]], previous_shot: dict[str, Any],
                               current_shot: dict[str, Any], dialogue_events: list[dict[str, Any]],
                               face_events: list[dict[str, Any]],
                               observation_provenance: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    dialogue = validate_dialogue_timeline(dialogue_events)
    dialogue["face"] = validate_face_timeline(face_events)
    bundle = {"schema": "scene-control-bundle/v1", "camera_actor": separate_camera_and_actor(camera, actor),
              "ownership": validate_ownership_events(ownership_events),
              "interaction": assess_interaction_causality(interaction_events),
              "occlusion": validate_occlusion_identity(occlusion_track),
              "continuity": validate_cross_shot_continuity(previous_shot, current_shot), "dialogue": dialogue}
    if observation_provenance is not None:
        bundle["observation_provenance"] = deepcopy(observation_provenance)
    return bundle


def validate_scene_control_bundle(bundle: dict[str, Any]) -> dict[str, Any]:
    """Validate the stable top-level scene bundle before it crosses a provider boundary."""
    required = ("camera_actor", "ownership", "interaction", "occlusion", "continuity", "dialogue")
    if not isinstance(bundle, dict) or bundle.get("schema") != "scene-control-bundle/v1":
        raise ValueError("scene-control-bundle/v1 required")
    if set(bundle) - {"schema", *required, "observation_provenance"}:
        raise ValueError("unexpected scene control bundle field")
    if any(not isinstance(bundle.get(name), dict) for name in required):
        raise ValueError("scene-control-bundle groups must be objects")
    camera_actor = bundle["camera_actor"]
    camera, actor, world = (camera_actor.get(name) for name in ("camera_track", "actor_track", "world_track"))
    if not all(isinstance(track, list) and track for track in (camera, actor, world)):
        raise ValueError("scene camera and actor tracks must be non-empty lists")
    if len(camera) != len(actor) or len(actor) != len(world):
        raise ValueError("scene camera and actor tracks must align")
    for camera_point, actor_point, world_point in zip(camera, actor, world):
        points = (camera_point, actor_point, world_point)
        if any(not isinstance(point, dict) for point in points):
            raise ValueError("scene track point must be an object")
        values = (camera_point.get("x"), camera_point.get("y"), actor_point.get("x"), actor_point.get("y"),
                  world_point.get("x"), world_point.get("y"))
        if any(not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value)
               for value in values):
            raise ValueError("scene track coordinates must be finite numbers")
        if not math.isclose(world_point["x"], camera_point["x"] + actor_point["x"], abs_tol=1e-6) or not math.isclose(world_point["y"], camera_point["y"] + actor_point["y"], abs_tol=1e-6):
            raise ValueError("world track must equal actor plus camera")
    for name in ("ownership", "interaction", "occlusion", "continuity"):
        if not isinstance(bundle[name].get("passed"), bool):
            raise ValueError(f"scene {name} group must report passed")
    dialogue = bundle["dialogue"]
    if not isinstance(dialogue.get("passed"), bool) or not isinstance(dialogue.get("face"), dict) or not isinstance(dialogue["face"].get("passed"), bool):
        raise ValueError("scene dialogue and face groups must report passed")
    provenance = bundle.get("observation_provenance")
    if provenance is not None:
        if not isinstance(provenance, dict):
            raise ValueError("scene observation provenance must be an object")
        for source in provenance.values():
            confidence = source.get("confidence") if isinstance(source, dict) else None
            if (not isinstance(source, dict) or not isinstance(source.get("source"), str)
                    or not source["source"].strip() or not isinstance(source.get("sample_count"), int)
                    or isinstance(source["sample_count"], bool) or source["sample_count"] < 0
                    or (confidence is not None and (not isinstance(confidence, (int, float))
                                                   or isinstance(confidence, bool)
                                                   or not math.isfinite(confidence) or not 0 <= confidence <= 1))):
                raise ValueError("invalid scene observation provenance")
    return deepcopy(bundle)


def assess_scene_control(bundle: dict[str, Any]) -> dict[str, Any]:
    """Fail closed when a supplied scene constraint bundle reports a violation."""
    checked = validate_scene_control_bundle(bundle)
    groups = {
        "ownership": checked["ownership"]["passed"],
        "interaction": checked["interaction"]["passed"],
        "occlusion": checked["occlusion"]["passed"],
        "continuity": checked["continuity"]["passed"],
        "dialogue": checked["dialogue"]["passed"] and checked["dialogue"]["face"]["passed"],
    }
    failed = [name for name, passed in groups.items() if not passed]
    if any(name in {"occlusion", "continuity"} for name in failed):
        retry_stage = "coarse_generation"
    elif any(name in {"ownership", "interaction"} for name in failed):
        retry_stage = "action_translation"
    elif failed:
        retry_stage = "supplement"
    else:
        retry_stage = None
    return {"passed": not failed, "failed_groups": failed, "retry_stage": retry_stage}

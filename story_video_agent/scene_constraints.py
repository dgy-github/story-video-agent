"""Deterministic scene-level constraints for video-to-video translation."""
from __future__ import annotations
from copy import deepcopy
from dataclasses import dataclass
import math
from typing import Any


# A scene may legitimately have no dialogue, hand-off, or visible occlusion.
# The caller must say so explicitly when building the evidence-aware v2
# bundle.  Treating an empty detector payload as a successful check would let
# a required constraint bypass the fine-generation gate.
SCENE_REQUIREMENT_GROUPS = ("camera_actor", "ownership", "interaction", "occlusion", "continuity", "dialogue", "face")
SCENE_REQUIREMENT_STATES = {"required", "not_applicable"}
EVIDENCE_STATUSES = {"satisfied", "violated", "not_applicable", "insufficient_evidence"}
EVIDENCE_MINIMUM_SAMPLES = {
    "camera_actor": 1,
    "ownership": 1,
    # A causal interaction needs at least a cause and a response.
    "interaction": 2,
    "occlusion": 1,
    "continuity": 2,
    "dialogue": 1,
    "face": 1,
}
EVIDENCE_MINIMUM_REFS = {name: 1 for name in SCENE_REQUIREMENT_GROUPS}
EVIDENCE_MINIMUM_REFS["continuity"] = 2


def validate_evidence_refs(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate content-addressed source spans used by evidence-aware controls."""
    if not isinstance(refs, list):
        raise ValueError("evidence_refs must be a list")
    normalized: list[dict[str, Any]] = []
    prefix = "artifact://sha256/"
    for ref in refs:
        if not isinstance(ref, dict) or set(ref) - {"artifact_ref", "start_seconds", "end_seconds", "story_span"}:
            raise ValueError("invalid evidence reference")
        artifact_ref, start, end = ref.get("artifact_ref"), ref.get("start_seconds"), ref.get("end_seconds")
        if (not isinstance(artifact_ref, str) or not artifact_ref.startswith(prefix)
                or len(artifact_ref) != len(prefix) + 64
                or any(char not in "0123456789abcdef" for char in artifact_ref[len(prefix):])):
            raise ValueError("evidence artifact_ref must be a content-addressed SHA-256 reference")
        if (not isinstance(start, (int, float)) or isinstance(start, bool) or not math.isfinite(start)
                or not isinstance(end, (int, float)) or isinstance(end, bool) or not math.isfinite(end)
                or start < 0 or end <= start or end > 5):
            raise ValueError("evidence time range is invalid")
        story_span = ref.get("story_span")
        if story_span is not None and (not isinstance(story_span, str) or not story_span.strip()):
            raise ValueError("evidence story_span must be non-blank when supplied")
        entry = {"artifact_ref": artifact_ref, "start_seconds": float(start), "end_seconds": float(end)}
        if story_span is not None:
            entry["story_span"] = story_span
        normalized.append(entry)
    return normalized


def validate_scene_requirements(requirements: dict[str, str]) -> dict[str, str]:
    """Validate the caller's applicability declaration for a v2 scene bundle.

    ``not_applicable`` is a deliberate production decision, not a default for
    a missing detector result.  Keeping the manifest in the bundle makes that
    decision auditable downstream.
    """
    if not isinstance(requirements, dict) or set(requirements) != set(SCENE_REQUIREMENT_GROUPS):
        raise ValueError("scene requirements must declare every constraint group")
    if any(value not in SCENE_REQUIREMENT_STATES for value in requirements.values()):
        raise ValueError("scene requirements must use required or not_applicable")
    if requirements["camera_actor"] != "required":
        raise ValueError("camera_actor evidence is always required for a scene bundle")
    return dict(requirements)


def _evidence_result(*, requirement: str, passed: bool, sample_count: int,
                     minimum_samples: int, sources: list[str],
                     evidence_refs: list[dict[str, Any]], minimum_refs: int) -> dict[str, Any]:
    if requirement == "not_applicable":
        status, reason = "not_applicable", "declared_not_applicable"
    elif not passed:
        status, reason = "violated", "constraint_violation"
    elif sample_count < minimum_samples or not sources or len(evidence_refs) < minimum_refs:
        status, reason = "insufficient_evidence", "required_evidence_missing"
    else:
        status, reason = "satisfied", "evidence_validated"
    return {"status": status, "required": requirement == "required",
            "sample_count": sample_count, "sources": list(dict.fromkeys(sources)),
            "evidence_refs": evidence_refs, "reason": reason}


def _provenance_sources(provenance: dict[str, dict[str, Any]], *names: str) -> list[str]:
    return [entry["source"] for name in names
            if isinstance((entry := provenance.get(name)), dict)
            and isinstance(entry.get("source"), str) and entry["source"].strip()]


def _provenance_evidence_refs(provenance: dict[str, dict[str, Any]], *names: str) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    for name in names:
        entry = provenance.get(name)
        if isinstance(entry, dict):
            refs.extend(validate_evidence_refs(entry.get("evidence_refs", [])))
    return refs


def separate_camera_and_actor(camera: list[dict[str, float]], actor: list[dict[str, float]]) -> dict[str, Any]:
    if (not isinstance(camera, list) or not isinstance(actor, list)
            or len(camera) != len(actor) or not camera):
        raise ValueError("camera and actor tracks must align")
    world = []
    previous_time: float | None = None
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
            if (not isinstance(camera_time, (int, float)) or isinstance(camera_time, bool)
                    or not math.isfinite(camera_time) or not 0 <= camera_time <= 5
                    or (previous_time is not None and camera_time <= previous_time)):
                raise ValueError("camera and actor times must be finite and strictly increasing from 0 to 5")
            point["time_seconds"] = float(camera_time)
            previous_time = float(camera_time)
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


def _build_constraint_groups(*, camera: list[dict[str, float]], actor: list[dict[str, float]],
                             ownership_events: list[dict[str, str]], interaction_events: list[dict[str, Any]],
                             occlusion_track: list[dict[str, Any]], previous_shot: dict[str, Any],
                             current_shot: dict[str, Any], dialogue_events: list[dict[str, Any]],
                             face_events: list[dict[str, Any]]) -> dict[str, Any]:
    ownership = validate_ownership_events(ownership_events)
    ownership["event_count"] = len(ownership_events)
    interaction = assess_interaction_causality(interaction_events)
    interaction["event_count"] = len(interaction_events)
    dialogue = validate_dialogue_timeline(dialogue_events)
    dialogue["face"] = validate_face_timeline(face_events)
    return {"camera_actor": separate_camera_and_actor(camera, actor),
            "ownership": ownership,
            "interaction": interaction,
            "occlusion": validate_occlusion_identity(occlusion_track),
            "continuity": validate_cross_shot_continuity(previous_shot, current_shot),
            "dialogue": dialogue}


def _build_evidence(*, requirements: dict[str, str], provenance: dict[str, dict[str, Any]],
                    groups: dict[str, Any], camera_actor_samples: int,
                    previous_shot: dict[str, Any], current_shot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Attach auditable evidence status to each constraint group.

    A validator result alone cannot prove that a detector actually supplied
    evidence.  This function deliberately counts samples separately from the
    boolean result, so a required empty payload becomes ``insufficient_evidence``.
    """
    counts = {
        "camera_actor": camera_actor_samples,
        "ownership": int(groups["ownership"].get("event_count", 0)),
        "interaction": int(groups["interaction"].get("event_count", 0)),
        "occlusion": int(provenance.get("occlusion", {}).get("sample_count", 0)),
        "continuity": int(bool(previous_shot)) + int(bool(current_shot)),
        "dialogue": int(provenance.get("asr", {}).get("sample_count", 0)),
        "face": int(provenance.get("face", {}).get("sample_count", 0)),
    }
    source_names = {
        "camera_actor": ("pose",),
        "ownership": ("objects",),
        "interaction": ("pose", "objects"),
        "occlusion": ("occlusion",),
        "continuity": (),
        "dialogue": ("asr",),
        "face": ("face",),
    }
    evidence: dict[str, dict[str, Any]] = {}
    for name in SCENE_REQUIREMENT_GROUPS:
        result = (groups["dialogue"]["face"] if name == "face"
                  else groups[name])
        refs = (validate_evidence_refs(previous_shot.get("evidence_refs", []))
                + validate_evidence_refs(current_shot.get("evidence_refs", []))
                if name == "continuity"
                else _provenance_evidence_refs(provenance, *source_names[name]))
        evidence[name] = _evidence_result(
            requirement=requirements[name],
            passed=True if name == "camera_actor" else bool(result.get("passed")),
            sample_count=counts[name], minimum_samples=EVIDENCE_MINIMUM_SAMPLES[name],
            sources=(['previous_shot', 'current_shot'] if name == "continuity" and counts[name] == 2
                     else _provenance_sources(provenance, *source_names[name])),
            evidence_refs=refs, minimum_refs=EVIDENCE_MINIMUM_REFS[name],
        )
    return evidence


def build_scene_control_bundle(*, camera: list[dict[str, float]], actor: list[dict[str, float]],
                               ownership_events: list[dict[str, str]], interaction_events: list[dict[str, Any]],
                               occlusion_track: list[dict[str, Any]], previous_shot: dict[str, Any],
                               current_shot: dict[str, Any], dialogue_events: list[dict[str, Any]],
                               face_events: list[dict[str, Any]],
                               observation_provenance: dict[str, dict[str, Any]] | None = None,
                               requirements: dict[str, str] | None = None) -> dict[str, Any]:
    groups = _build_constraint_groups(
        camera=camera, actor=actor, ownership_events=ownership_events,
        interaction_events=interaction_events, occlusion_track=occlusion_track,
        previous_shot=previous_shot, current_shot=current_shot,
        dialogue_events=dialogue_events, face_events=face_events)
    bundle = {"schema": "scene-control-bundle/v1", **groups}
    if observation_provenance is not None:
        bundle["observation_provenance"] = deepcopy(observation_provenance)
    if requirements is not None:
        requirements = validate_scene_requirements(requirements)
        if observation_provenance is None:
            raise ValueError("evidence-aware scene bundles require observation provenance")
        provenance = observation_provenance
        bundle["schema"] = "scene-control-bundle/v2"
        bundle["requirements"] = requirements
        bundle["evidence"] = _build_evidence(
            requirements=requirements, provenance=provenance, groups=groups,
            camera_actor_samples=len(camera), previous_shot=previous_shot, current_shot=current_shot)
        # v2 is a public, evidence-bearing contract.  Validate the object at
        # construction time too, rather than returning a malformed bundle for
        # a later workflow boundary to discover.
        return validate_scene_control_bundle_v2(bundle)
    return bundle


def _validate_scene_control_bundle_v1(bundle: dict[str, Any]) -> dict[str, Any]:
    """Validate the backwards-compatible scene bundle before a provider call."""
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
    previous_time: float | None = None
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
        times = tuple(point.get("time_seconds") for point in points)
        if any(time is not None for time in times):
            if (any(not isinstance(time, (int, float)) or isinstance(time, bool)
                    or not math.isfinite(time) or not 0 <= time <= 5 for time in times)
                    or len(set(times)) != 1 or (previous_time is not None and times[0] <= previous_time)):
                raise ValueError("scene track times must be aligned finite values from 0 to 5")
            previous_time = float(times[0])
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


def validate_scene_control_bundle_v2(bundle: dict[str, Any]) -> dict[str, Any]:
    """Validate an evidence-aware scene bundle at the provider boundary.

    v2 is intentionally stricter than v1: every applicability decision and
    every evidence status must be present.  This lets Rust/other consumers
    reject ``insufficient_evidence`` instead of interpreting an empty list as
    a successful detector result.
    """
    if not isinstance(bundle, dict) or bundle.get("schema") != "scene-control-bundle/v2":
        raise ValueError("scene-control-bundle/v2 required")
    expected = {"schema", "camera_actor", "ownership", "interaction", "occlusion",
                "continuity", "dialogue", "observation_provenance", "requirements", "evidence"}
    if set(bundle) != expected:
        raise ValueError("scene-control-bundle/v2 fields are incomplete or unexpected")
    # Reuse all geometric/timeline and provenance checks from the v1 shape.
    legacy = dict(bundle)
    legacy["schema"] = "scene-control-bundle/v1"
    legacy.pop("requirements")
    legacy.pop("evidence")
    _validate_scene_control_bundle_v1(legacy)
    requirements = validate_scene_requirements(bundle["requirements"])
    provenance = bundle["observation_provenance"]
    if set(provenance) != {"pose", "objects", "occlusion", "face", "asr"}:
        raise ValueError("scene-control-bundle/v2 requires complete observation provenance")
    for source in provenance.values():
        required_source_fields = {"source", "confidence", "sample_count"}
        allowed_source_fields = required_source_fields | {"evidence_refs"}
        if (not isinstance(source, dict)
                or not required_source_fields <= set(source)
                or set(source) - allowed_source_fields):
            raise ValueError("invalid scene observation provenance fields")
        if "evidence_refs" in source:
            refs = validate_evidence_refs(source["evidence_refs"])
            if refs != source["evidence_refs"]:
                raise ValueError("scene observation evidence references must be normalized")
    evidence = bundle["evidence"]
    if not isinstance(evidence, dict) or set(evidence) != set(SCENE_REQUIREMENT_GROUPS):
        raise ValueError("scene evidence must declare every constraint group")
    group_passed = {
        "camera_actor": True,
        "ownership": bundle["ownership"]["passed"],
        "interaction": bundle["interaction"]["passed"],
        "occlusion": bundle["occlusion"]["passed"],
        "continuity": bundle["continuity"]["passed"],
        "dialogue": bundle["dialogue"]["passed"],
        "face": bundle["dialogue"]["face"]["passed"],
    }
    expected_reasons = {
        "satisfied": "evidence_validated",
        "violated": "constraint_violation",
        "not_applicable": "declared_not_applicable",
        "insufficient_evidence": "required_evidence_missing",
    }
    for name in SCENE_REQUIREMENT_GROUPS:
        entry = evidence[name]
        if not isinstance(entry, dict) or set(entry) != {"status", "required", "sample_count", "sources", "evidence_refs", "reason"}:
            raise ValueError("invalid scene evidence entry")
        if entry["status"] not in EVIDENCE_STATUSES or entry["required"] != (requirements[name] == "required"):
            raise ValueError("scene evidence status does not match requirement")
        if (not isinstance(entry["sample_count"], int) or isinstance(entry["sample_count"], bool)
                or entry["sample_count"] < 0 or not isinstance(entry["sources"], list)
                or any(not isinstance(source, str) or not source.strip() for source in entry["sources"])
                or entry["reason"] != expected_reasons[entry["status"]]):
            raise ValueError("invalid scene evidence metadata")
        refs = validate_evidence_refs(entry["evidence_refs"])
        if refs != entry["evidence_refs"]:
            raise ValueError("scene evidence references must be normalized")
        required = requirements[name] == "required"
        minimum = EVIDENCE_MINIMUM_SAMPLES[name]
        minimum_refs = EVIDENCE_MINIMUM_REFS[name]
        if entry["status"] == "not_applicable":
            valid = not required and group_passed[name]
        elif entry["status"] == "satisfied":
            valid = (required and group_passed[name] and entry["sample_count"] >= minimum
                     and bool(entry["sources"]) and len(refs) >= minimum_refs)
        elif entry["status"] == "violated":
            valid = (required and not group_passed[name] and entry["sample_count"] >= minimum
                     and bool(entry["sources"]) and len(refs) >= minimum_refs)
        else:
            valid = (required and group_passed[name]
                     and (entry["sample_count"] < minimum or not entry["sources"] or len(refs) < minimum_refs))
        if not valid:
            raise ValueError("scene evidence status contradicts its constraint result")
    return deepcopy(bundle)


def validate_scene_control_bundle(bundle: dict[str, Any]) -> dict[str, Any]:
    """Validate either the legacy v1 or evidence-aware v2 scene bundle."""
    if isinstance(bundle, dict) and bundle.get("schema") == "scene-control-bundle/v2":
        return validate_scene_control_bundle_v2(bundle)
    return _validate_scene_control_bundle_v1(bundle)


def assess_scene_control(bundle: dict[str, Any]) -> dict[str, Any]:
    """Fail closed when a supplied scene constraint bundle reports a violation."""
    checked = validate_scene_control_bundle(bundle)
    if checked["schema"] == "scene-control-bundle/v2":
        evidence = checked["evidence"]
        failed = [name for name, entry in evidence.items()
                  if entry["status"] in {"violated", "insufficient_evidence"}]
        insufficient = [name for name, entry in evidence.items()
                        if entry["status"] == "insufficient_evidence"]
        if any(name in {"camera_actor", "occlusion", "continuity"} for name in failed):
            retry_stage = "coarse_generation"
        elif any(name in {"ownership", "interaction"} for name in failed):
            retry_stage = "action_translation"
        elif failed:
            retry_stage = "supplement"
        else:
            retry_stage = None
        return {"passed": not failed, "failed_groups": failed,
                "insufficient_evidence_groups": insufficient, "retry_stage": retry_stage}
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

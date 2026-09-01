"""Deterministic 2D reference skeletons and trajectory comparison."""
from __future__ import annotations
from math import hypot
from typing import Any

JOINTS = ("head", "shoulder_l", "shoulder_r", "elbow_l", "elbow_r", "wrist_l", "wrist_r",
          "hip_l", "hip_r", "knee_l", "knee_r", "ankle_l", "ankle_r")

def _pose(dx=0.0, dy=0.0, turn=0.0, reach=0.0):
    base = {"head": (0, -1.7), "shoulder_l": (-.35, -1.35), "shoulder_r": (.35, -1.35),
            "elbow_l": (-.55, -.85), "elbow_r": (.55, -.85), "wrist_l": (-.6, -.35), "wrist_r": (.6, -.35),
            "hip_l": (-.25, -.75), "hip_r": (.25, -.75), "knee_l": (-.3, -.35), "knee_r": (.3, -.35),
            "ankle_l": (-.3, 0), "ankle_r": (.3, 0)}
    return {joint: (x + dx + (turn * (-y if joint in {"head", "shoulder_l", "shoulder_r"} else 0)),
                   y + dy + (reach if joint.startswith("wrist") else 0)) for joint, (x, y) in base.items()}

def reference_keyframes(action_id: str) -> list[dict[str, Any]]:
    """Return keyframes with normalized coordinates (x right, y up) and events."""
    if action_id == "turn_and_leave_v1":
        specs = [(0, 0, 0, 0, 0, "hold"), (1, 0, 0, .1, 0, "head_turn"), (2.2, 0, 0, .25, 0, "shoulder_turn"), (3.2, 0, 0, .45, 0, "feet_turn"), (5, .8, 0, .45, 0, "walk_two_steps")]
    elif action_id == "walk_three_steps_stop_v1":
        specs = [(0, 0, 0, 0, 0, "ready"), (1.5, .35, 0, 0, 0, "step_1"), (2.6, .7, 0, 0, 0, "step_2"), (3.8, 1.05, 0, 0, 0, "step_3"), (5, 1.05, 0, 0, 0, "stop")]
    elif action_id == "sit_down_v1":
        specs = [(0, 0, 0, 0, 0, "align"), (1, -.1, -.05, 0, 0, "bend"), (3.5, -.1, -.35, 0, 0, "seat_contact"), (5, -.1, -.45, 0, 0, "seated")]
    elif action_id == "pick_up_object_v1":
        specs = [(0, 0, 0, 0, 0, "look"), (1, 0, 0, 0, -.15, "reach"), (2.5, 0, 0, 0, -.55, "contact"), (3.5, 0, .05, 0, -.55, "grasp"), (5, 0, .1, 0, -.1, "lift")]
    elif action_id == "hand_over_object_v1":
        specs = [(0, 0, 0, 0, 0, "A_hold"), (1.5, 0, 0, 0, -.4, "A_extend"), (3, .5, 0, 0, -.4, "B_contact"), (4, .5, 0, 0, -.1, "ownership_switch"), (5, .5, 0, 0, 0, "release")]
    else:
        raise ValueError("unknown action id")
    return [{"time_seconds": t, "joints": _pose(dx, dy, turn, reach), "event": event} for t, dx, dy, turn, reach, event in specs]

def sample_trajectory(keyframes: list[dict[str, Any]], times: list[float]) -> list[dict[str, tuple[float, float]]]:
    if not keyframes or any(t < 0 or t > 5 for t in times): raise ValueError("invalid trajectory sample")
    result = []
    for time in times:
        right = next((frame for frame in keyframes if frame["time_seconds"] >= time), keyframes[-1])
        left = next((frame for frame in reversed(keyframes) if frame["time_seconds"] <= time), keyframes[0])
        span = right["time_seconds"] - left["time_seconds"]; ratio = 0 if span == 0 else (time - left["time_seconds"]) / span
        result.append({joint: (left["joints"][joint][0] + ratio * (right["joints"][joint][0] - left["joints"][joint][0]), left["joints"][joint][1] + ratio * (right["joints"][joint][1] - left["joints"][joint][1])) for joint in JOINTS})
    return result

def compare_trajectories(reference: list[dict[str, Any]], observed: list[dict[str, Any]], *, tolerance: float = .25) -> dict[str, Any]:
    if len(reference) != len(observed) or not reference: raise ValueError("trajectory lengths must match")
    errors = []
    for expected, actual in zip(reference, observed):
        distances = [hypot(expected["joints"][j][0] - actual["joints"][j][0], expected["joints"][j][1] - actual["joints"][j][1]) for j in JOINTS]
        errors.append(sum(distances) / len(distances))
    mean_error = sum(errors) / len(errors)
    violations = []
    ref_dx = reference[-1]["joints"]["hip_r"][0] - reference[0]["joints"]["hip_r"][0]
    obs_dx = observed[-1]["joints"]["hip_r"][0] - observed[0]["joints"]["hip_r"][0]
    if abs(ref_dx) > .1 and ref_dx * obs_dx < 0: violations.append("mirrored_direction")
    expected_events = [frame.get("event") for frame in reference if frame.get("event")]
    observed_events = [frame.get("event") for frame in observed if frame.get("event")]
    if expected_events != observed_events: violations.append("missing_phase")
    return {"mean_joint_error": round(mean_error, 5), "max_joint_error": round(max(errors), 5),
            "passed": mean_error <= tolerance and max(errors) <= tolerance * 2 and not violations,
            "violations": violations}

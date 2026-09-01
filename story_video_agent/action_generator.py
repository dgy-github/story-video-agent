"""Generate an auditable action-control bundle for video translation models."""
from __future__ import annotations
import json
import math
from pathlib import Path
from typing import Any
from .action_units import classic_action_unit, validate_action_unit
from .skeleton import reference_keyframes, sample_trajectory


def _round_pose(pose: dict[str, tuple[float, float]]) -> dict[str, list[float]]:
    return {joint: [round(x, 5), round(y, 5)] for joint, (x, y) in pose.items()}


def action_constraint_prompt(unit: dict[str, Any], keyframes: list[dict[str, Any]]) -> str:
    phases = "；".join(f"{p['start_seconds']:g}-{p['end_seconds']:g}s {p['action']}" for p in unit["phases"])
    constraints = "；".join(unit["constraints"])
    events = " → ".join(f"{f['time_seconds']:g}s:{f['event']}" for f in keyframes)
    return (f"将输入真人视频翻译为动漫角色视频。保持原镜头、空间方向和表演节奏，不重新编排动作。"
            f"动作单元 {unit['action_id']}（{unit['name']}），严格持续 5 秒。"
            f"阶段：{phases}。关键事件：{events}。硬约束：{constraints}。"
            "人物外观可以改变；骨架轨迹、左右方向、步数、接触关系、物体所有权和动作先后不得改变。"
            "禁止新增动作、删除阶段、镜像、脚底滑行、肢体跳变、道具穿透或改变摄像机运动。")


def generate_action_bundle(action: str | dict[str, Any], *, sample_fps: int = 4) -> dict[str, Any]:
    if not isinstance(sample_fps, int) or isinstance(sample_fps, bool) or not 1 <= sample_fps <= 30:
        raise ValueError("sample_fps must be between 1 and 30")
    unit = classic_action_unit(action) if isinstance(action, str) else validate_action_unit(action)
    unit = validate_action_unit(unit)
    frames = reference_keyframes(unit["action_id"])
    times = [index / sample_fps for index in range(5 * sample_fps + 1)]
    samples = sample_trajectory(frames, times)
    encoded_frames = [{"time_seconds": frame["time_seconds"], "event": frame["event"],
                       "joints": _round_pose(frame["joints"])} for frame in frames]
    trajectory = [{"time_seconds": time, "joints": _round_pose(pose)} for time, pose in zip(times, samples)]
    return {"schema": "action-control-bundle/v1", "action_unit": unit, "coordinate_system":
            {"dimensions": 2, "x_axis": "right", "y_axis": "up", "units": "normalized_body_height"},
            "sample_fps": sample_fps, "keyframes": encoded_frames, "trajectory": trajectory,
            "constraint_prompt": action_constraint_prompt(unit, frames)}


def validate_action_control_bundle(bundle: dict[str, Any]) -> dict[str, Any]:
    """Validate action controls before they are sent to an external runtime."""
    if not isinstance(bundle, dict) or bundle.get("schema") != "action-control-bundle/v1":
        raise ValueError("action-control-bundle/v1 required")
    expected = {"schema", "action_unit", "coordinate_system", "sample_fps", "keyframes", "trajectory", "constraint_prompt"}
    if set(bundle) != expected:
        raise ValueError("unexpected or missing action control bundle field")
    validate_action_unit(bundle["action_unit"])
    if bundle["coordinate_system"] != {"dimensions": 2, "x_axis": "right", "y_axis": "up",
                                        "units": "normalized_body_height"}:
        raise ValueError("unsupported action coordinate system")
    fps = bundle["sample_fps"]
    if not isinstance(fps, int) or isinstance(fps, bool) or not 1 <= fps <= 30:
        raise ValueError("action sample_fps must be between 1 and 30")
    if not isinstance(bundle["keyframes"], list) or len(bundle["keyframes"]) < 2:
        raise ValueError("action controls require at least two keyframes")
    if not isinstance(bundle["trajectory"], list) or len(bundle["trajectory"]) != 5 * fps + 1:
        raise ValueError("action trajectory must sample the complete five-second unit")
    for sequence in (bundle["keyframes"], bundle["trajectory"]):
        previous_time = -1.0
        for frame in sequence:
            time = frame.get("time_seconds") if isinstance(frame, dict) else None
            joints = frame.get("joints") if isinstance(frame, dict) else None
            if (not isinstance(time, (int, float)) or isinstance(time, bool) or not math.isfinite(time)
                    or not 0 <= time <= 5 or time < previous_time or not isinstance(joints, dict) or not joints):
                raise ValueError("invalid action trajectory frame")
            for point in joints.values():
                if (not isinstance(point, (list, tuple)) or len(point) != 2
                        or any(not isinstance(value, (int, float)) or isinstance(value, bool)
                               or not math.isfinite(value) for value in point)):
                    raise ValueError("action joint coordinates must be finite 2D points")
            previous_time = float(time)
    if not math.isclose(bundle["trajectory"][0]["time_seconds"], 0) or not math.isclose(bundle["trajectory"][-1]["time_seconds"], 5):
        raise ValueError("action trajectory must begin at zero and end at five seconds")
    if not isinstance(bundle["constraint_prompt"], str) or not bundle["constraint_prompt"].strip():
        raise ValueError("action control bundle requires a constraint prompt")
    return json.loads(json.dumps(bundle, ensure_ascii=False))


def export_action_bundle(bundle: dict[str, Any], target: Path) -> Path:
    bundle = validate_action_control_bundle(bundle)
    target = Path(target)
    if target.suffix.lower() != ".json": raise ValueError("target must be a JSON file")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(bundle, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return target

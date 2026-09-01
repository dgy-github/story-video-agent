"""Five-second action units for motion-faithful video translation."""
from __future__ import annotations
from copy import deepcopy
from typing import Any

ACTION_DURATION_SECONDS = 5.0
FIDELITY_WEIGHTS = {"pose_trajectory": .30, "timing": .20, "spatial_path": .15,
                    "contact": .15, "semantics": .10, "camera": .10}
FIDELITY_THRESHOLDS = {name: .80 for name in FIDELITY_WEIGHTS}
HARD_FAILURES = {"mirrored_direction", "missing_phase", "broken_contact", "camera_motion_changed"}


def _unit(action_id: str, name: str, phases: list[tuple[float, float, str]], constraints: list[str]) -> dict[str, Any]:
    return {"schema": "action-unit/v1", "action_id": action_id, "name": name,
            "duration_seconds": ACTION_DURATION_SECONDS,
            "phases": [{"start_seconds": start, "end_seconds": end, "action": action}
                       for start, end, action in phases],
            "constraints": constraints}


CLASSIC_ACTION_UNITS = {
    "turn_and_leave_v1": _unit("turn_and_leave_v1", "转身离开", [
        (0, 1, "保持站立并短暂停留"), (1, 2.2, "头部先转，肩部随后旋转"),
        (2.2, 3.2, "髋部与双脚完成转向"), (3.2, 5, "向前走两步并远离镜头")],
        ["不得左右镜像", "头部动作早于肩部", "双脚不得滑行", "镜头保持固定"]),
    "walk_three_steps_stop_v1": _unit("walk_three_steps_stop_v1", "向前走三步并停止", [
        (0, .5, "站立准备"), (.5, 3.8, "向前完成三步"), (3.8, 5, "减速并稳定停止")],
        ["步数保持三步", "停止位置保持一致", "不得脚底滑行"]),
    "sit_down_v1": _unit("sit_down_v1", "坐下", [
        (0, 1, "后退并对准座椅"), (1, 3.5, "屈膝并降低重心"), (3.5, 5, "接触座椅并坐稳")],
        ["臀部必须接触座椅", "座椅位置不得漂移", "动作阶段不得省略"]),
    "pick_up_object_v1": _unit("pick_up_object_v1", "拿起桌面物品", [
        (0, 1, "视线锁定物品"), (1, 2.5, "伸手接近"), (2.5, 3.5, "接触并抓握"), (3.5, 5, "抬起并保持物品")],
        ["接触前物品不得移动", "抓握后物品必须跟随手部", "物品不得穿透手掌"]),
    "hand_over_object_v1": _unit("hand_over_object_v1", "递交物品", [
        (0, 1.5, "A 持物伸手"), (1.5, 3, "B 接触并抓握"), (3, 4, "A 松手完成所有权切换"), (4, 5, "双方收手")],
        ["必须存在双人角色", "物品所有权只能切换一次", "不得出现无主悬浮"]),
}


def classic_action_unit(action_id: str) -> dict[str, Any]:
    try: return deepcopy(CLASSIC_ACTION_UNITS[action_id])
    except KeyError as exc: raise ValueError("unknown classic action unit") from exc


def validate_action_unit(unit: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(unit, dict) or unit.get("schema") != "action-unit/v1":
        raise ValueError("action-unit/v1 required")
    if unit.get("duration_seconds") != ACTION_DURATION_SECONDS:
        raise ValueError("action unit duration must be exactly 5 seconds")
    phases = unit.get("phases")
    if not isinstance(phases, list) or not phases:
        raise ValueError("action unit requires phases")
    cursor = 0.0
    for phase in phases:
        start, end, action = phase.get("start_seconds"), phase.get("end_seconds"), phase.get("action")
        if start != cursor or not isinstance(end, (int, float)) or end <= start or not str(action).strip():
            raise ValueError("phases must be contiguous, ordered and described")
        cursor = float(end)
    if cursor != ACTION_DURATION_SECONDS:
        raise ValueError("phases must cover exactly 5 seconds")
    return deepcopy(unit)


def assess_action_fidelity(metrics: dict[str, Any] | None,
                           violations: list[str] | None = None) -> dict[str, Any]:
    supplied, failures, normalized = dict(metrics or {}), [], {}
    for name, weight in FIDELITY_WEIGHTS.items():
        value = supplied.get(name)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= 1:
            failures.append({"metric": name, "reason": "missing_or_invalid"})
            continue
        normalized[name] = float(value)
        if value < FIDELITY_THRESHOLDS[name]:
            failures.append({"metric": name, "reason": "below_threshold", "actual": float(value)})
    reported = list(violations or [])
    hard = sorted(set(reported) & HARD_FAILURES)
    weighted_score = sum(normalized.get(name, 0) * weight for name, weight in FIDELITY_WEIGHTS.items())
    passed = not failures and not hard
    retry_reason = "hard_invariant" if hard else ("fidelity_threshold" if failures else None)
    return {"passed": passed, "score": round(weighted_score, 4), "metrics": normalized,
            "failures": failures, "hard_failures": hard, "retry_stage": "action_translation" if not passed else None,
            "retry_reason": retry_reason}

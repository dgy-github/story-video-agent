from __future__ import annotations

from copy import deepcopy
from typing import Any
import math
from uuid import uuid4

from .quality import assess_video_quality
from .action_units import validate_action_unit, assess_action_fidelity
from .action_generator import generate_action_bundle, validate_action_control_bundle
from .scene_constraints import assess_scene_control, validate_scene_control_bundle
from .observations import observations_to_scene_bundle
from .admission import validate_generation_admission
from .control_plan import build_control_plan, normalize_rust_video_request
from .pipeline_validation import validate_video_pipeline


class VideoPromptWorkflow:
    """Plan coarse-to-fine video work without files, providers, or secrets."""

    def __init__(self, project_id: str) -> None:
        if not project_id.strip():
            raise ValueError("project_id must not be blank")
        self.project_id = project_id
        self._requests: list[dict[str, Any]] = []

    @property
    def requests(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._requests)

    def build_request(self, image_artifact_ref: str, story_spans: list[str],
                      shot: dict[str, Any], *, scene_control_bundle: dict[str, Any] | None = None,
                      action_control_bundle: dict[str, Any] | None = None) -> dict[str, Any]:
        """Build one closed Rust ``video-generation-request/v1`` object.

        A v1 Rust request cannot carry structured action or scene controls.
        Call :meth:`build_request_with_controls` or
        :meth:`build_pipeline_v2` when controls are required so they become
        hash-bound companion plans instead of silently disappearing or
        producing an object Rust rejects.
        """
        if not isinstance(shot, dict):
            raise ValueError("shot must be an object")
        if scene_control_bundle is not None or action_control_bundle is not None:
            raise ValueError("structured controls require build_request_with_controls")
        return self._append(image_artifact_ref, story_spans, self._compose(shot))

    def build_request_with_controls(self, image_artifact_ref: str, story_spans: list[str],
                                    shot: dict[str, Any], *,
                                    scene_control_bundle: dict[str, Any] | None = None,
                                    action_control_bundle: dict[str, Any] | None = None) -> dict[str, Any]:
        """Build a strict request and its required hash-bound control plan."""
        if not isinstance(shot, dict):
            raise ValueError("shot must be an object")
        controls = self._validate_controls(scene_control_bundle, action_control_bundle)
        if not controls:
            raise ValueError("at least one structured control bundle is required")
        request = self._append(image_artifact_ref, story_spans, self._compose(shot, controls))
        return {"request": request, "control_plan": build_control_plan(request, controls)}

    def build_pipeline(self, image_artifact_ref: str, story_spans: list[str],
                       shot: dict[str, Any], *, coarse_duration_seconds: int = 5,
                       crop_start_seconds: int = 0, crop_end_seconds: int | None = None,
                       missing_segments: list[dict[str, Any]] | None = None,
                       quality: dict[str, Any] | None = None,
                       generation_admission: dict[str, Any] | None = None,
                       action_unit: dict[str, Any] | None = None,
                       action_metrics: dict[str, Any] | None = None,
                       action_violations: list[str] | None = None,
                       scene_control_bundle: dict[str, Any] | None = None,
                       action_control_bundle: dict[str, Any] | None = None,
                       observations: dict[str, dict[str, Any]] | None = None,
                       scene_requirements: dict[str, str] | None = None,
                       previous_shot: dict[str, Any] | None = None,
                       coarse_provider: str = "aliyun",
                       coarse_model: str = "wan",
                       fine_provider: str = "kling",
                       fine_model: str = "kling-video") -> dict[str, Any]:
        """Build a pipeline, selecting v2 whenever structured controls are used.

        No-control calls retain the v1 shape.  Controlled calls are routed to
        the companion-plan v2 shape so existing callers do not accidentally
        send bundles inside the closed Rust v1 request.
        """
        use_v2 = any(value is not None for value in (
            action_unit, scene_control_bundle, action_control_bundle, observations,
        ))
        return self._build_pipeline(
            image_artifact_ref, story_spans, shot,
            coarse_duration_seconds=coarse_duration_seconds,
            crop_start_seconds=crop_start_seconds,
            crop_end_seconds=crop_end_seconds,
            missing_segments=missing_segments,
            quality=quality,
            generation_admission=generation_admission,
            action_unit=action_unit,
            action_metrics=action_metrics,
            action_violations=action_violations,
            scene_control_bundle=scene_control_bundle,
            action_control_bundle=action_control_bundle,
            observations=observations,
            scene_requirements=scene_requirements,
            previous_shot=previous_shot,
            coarse_provider=coarse_provider,
            coarse_model=coarse_model,
            fine_provider=fine_provider,
            fine_model=fine_model,
            pipeline_schema="video-generation-pipeline/v2" if use_v2 else "video-generation-pipeline/v1",
            use_companion_plans=use_v2,
            require_controls=False,
        )

    def build_pipeline_v2(self, image_artifact_ref: str, story_spans: list[str],
                          shot: dict[str, Any], *, coarse_duration_seconds: int = 5,
                          crop_start_seconds: int = 0, crop_end_seconds: int | None = None,
                          missing_segments: list[dict[str, Any]] | None = None,
                          quality: dict[str, Any] | None = None,
                          generation_admission: dict[str, Any] | None = None,
                          action_unit: dict[str, Any] | None = None,
                          action_metrics: dict[str, Any] | None = None,
                          action_violations: list[str] | None = None,
                          scene_control_bundle: dict[str, Any] | None = None,
                          action_control_bundle: dict[str, Any] | None = None,
                          observations: dict[str, dict[str, Any]] | None = None,
                          scene_requirements: dict[str, str] | None = None,
                          previous_shot: dict[str, Any] | None = None,
                          coarse_provider: str = "aliyun",
                          coarse_model: str = "wan",
                          fine_provider: str = "kling",
                          fine_model: str = "kling-video") -> dict[str, Any]:
        """Build a controlled v2 pipeline with strict requests and companion plans.

        Each coarse/fine request remains a closed Rust v1 object.  Its scene
        and/or action bundle is placed only in a hash-bound companion plan.
        A runtime must explicitly advertise control-plan support before it can
        execute that plan; the builder itself does not claim such a runtime is
        deployed.
        """
        return self._build_pipeline(
            image_artifact_ref, story_spans, shot,
            coarse_duration_seconds=coarse_duration_seconds,
            crop_start_seconds=crop_start_seconds,
            crop_end_seconds=crop_end_seconds,
            missing_segments=missing_segments,
            quality=quality,
            generation_admission=generation_admission,
            action_unit=action_unit,
            action_metrics=action_metrics,
            action_violations=action_violations,
            scene_control_bundle=scene_control_bundle,
            action_control_bundle=action_control_bundle,
            observations=observations,
            scene_requirements=scene_requirements,
            previous_shot=previous_shot,
            coarse_provider=coarse_provider,
            coarse_model=coarse_model,
            fine_provider=fine_provider,
            fine_model=fine_model,
            pipeline_schema="video-generation-pipeline/v2",
            use_companion_plans=True,
            require_controls=True,
        )

    def _build_pipeline(self, image_artifact_ref: str, story_spans: list[str],
                        shot: dict[str, Any], *, coarse_duration_seconds: int,
                        crop_start_seconds: int, crop_end_seconds: int | None,
                        missing_segments: list[dict[str, Any]] | None,
                        quality: dict[str, Any] | None,
                        generation_admission: dict[str, Any] | None,
                        action_unit: dict[str, Any] | None,
                        action_metrics: dict[str, Any] | None,
                        action_violations: list[str] | None,
                        scene_control_bundle: dict[str, Any] | None,
                        action_control_bundle: dict[str, Any] | None,
                        observations: dict[str, dict[str, Any]] | None,
                        scene_requirements: dict[str, str] | None,
                        previous_shot: dict[str, Any] | None,
                        coarse_provider: str, coarse_model: str,
                        fine_provider: str, fine_model: str,
                        pipeline_schema: str, use_companion_plans: bool,
                        require_controls: bool) -> dict[str, Any]:
        if not isinstance(shot, dict):
            raise ValueError("shot must be an object")
        if observations is not None:
            if scene_control_bundle is not None or not isinstance(observations, dict):
                raise ValueError("provide either observations or scene_control_bundle")
            required = {"pose", "objects", "occlusion", "face", "asr"}
            if set(observations) != required:
                raise ValueError("observations must contain pose, objects, occlusion, face and asr")
            scene_control_bundle = observations_to_scene_bundle(**observations,
                                                                 previous_shot=previous_shot or {},
                                                                 current_shot=shot,
                                                                 scene_requirements=scene_requirements)
        elif scene_requirements is not None:
            raise ValueError("scene_requirements requires raw observations")
        admission_record = (validate_generation_admission(generation_admission)
                            if generation_admission is not None else None)
        controls = self._validate_controls(scene_control_bundle, action_control_bundle)
        if action_control_bundle is None and action_unit is not None:
            action_id = action_unit.get("action_id") if isinstance(action_unit, dict) else None
            if isinstance(action_id, str):
                try:
                    action_control_bundle = generate_action_bundle(action_id)
                except ValueError:
                    # Custom units remain valid quality-gate inputs; only the
                    # built-in library has a deterministic skeleton generator.
                    pass
            controls = self._validate_controls(scene_control_bundle, action_control_bundle)
        if action_control_bundle is not None:
            bundled_unit = action_control_bundle.get("action_unit")
            validate_action_unit(bundled_unit)
            if action_unit is not None and action_unit != bundled_unit:
                raise ValueError("action unit conflicts with action control bundle")
            action_unit = bundled_unit
        if controls and not use_companion_plans:
            raise ValueError("structured controls require build_pipeline_v2")
        if use_companion_plans and not controls:
            if require_controls:
                raise ValueError("build_pipeline_v2 requires at least one structured control bundle")
            # A custom action unit may be used only as a quality-gate input;
            # retain the v2 envelope but expose no plan rather than inventing
            # a control bundle that was never supplied.
            use_companion_plans = False
            pipeline_schema = "video-generation-pipeline/v1"
        self._validate_ref(image_artifact_ref)
        self._validate_spans(story_spans)
        self._validate_route(coarse_provider, coarse_model)
        self._validate_route(fine_provider, fine_model)
        if (not isinstance(coarse_duration_seconds, (int, float)) or isinstance(coarse_duration_seconds, bool)
                or not math.isfinite(coarse_duration_seconds)
                or not isinstance(crop_start_seconds, (int, float)) or isinstance(crop_start_seconds, bool)
                or not math.isfinite(crop_start_seconds)
                or coarse_duration_seconds < 1 or crop_start_seconds < 0):
            raise ValueError("invalid coarse duration or crop start")
        crop_end = coarse_duration_seconds if crop_end_seconds is None else crop_end_seconds
        if (not isinstance(crop_end, (int, float)) or isinstance(crop_end, bool)
                or not math.isfinite(crop_end)
                or crop_end <= crop_start_seconds or crop_end > coarse_duration_seconds):
            raise ValueError("crop range must be inside coarse duration")
        supplements = self._validate_missing_segments(missing_segments or [])
        coarse_request = self._append(image_artifact_ref, story_spans,
                                      self._compose({**shot, "duration_seconds": coarse_duration_seconds}, controls),
                                      "coarse")
        coarse_control_plan = (build_control_plan(coarse_request, controls)
                               if use_companion_plans else None)
        coarse = {"stage": "coarse_generation", "provider": coarse_provider,
                  "model": coarse_model, "request": coarse_request}
        crop = {"stage": "crop", "source_request_id": coarse_request["request_id"],
                "start_seconds": crop_start_seconds, "end_seconds": crop_end}
        supplement = {"stage": "supplement", "source_request_id": coarse_request["request_id"],
                      "segments": supplements}
        assessment = {"stage": "quality_assessment", **assess_video_quality(quality),
                      "source_request_id": coarse_request["request_id"]}
        if admission_record is not None:
            # RAT-lite is an audit record.  It deliberately does not affect
            # quality, retry routing, candidate selection, or provider intent.
            assessment["generation_admission"] = admission_record
        if scene_control_bundle is not None:
            scene_assessment = assess_scene_control(scene_control_bundle)
            assessment["scene_control"] = scene_assessment
            if not scene_assessment["passed"]:
                assessment["passed"] = False
                reason_groups = scene_assessment.get("failed_groups", [])
                assessment["failures"].append({"metric": "scene_control",
                                               "reason": ",".join(reason_groups)})
                self._set_earliest_retry_stage(assessment, scene_assessment["retry_stage"])
        if action_unit is not None:
            validate_action_unit(action_unit)
            action_assessment = assess_action_fidelity(action_metrics, action_violations)
            assessment["action_fidelity"] = action_assessment
            if not action_assessment["passed"]:
                assessment["passed"] = False
                assessment["failures"].append({"metric": "action_fidelity", "reason": action_assessment["retry_reason"]})
                self._set_earliest_retry_stage(assessment, "action_translation")
        fine = None
        fine_control_plan = None
        if assessment["passed"]:
            fine_request = self._append(image_artifact_ref, story_spans,
                                        self._compose({**shot, "duration_seconds": crop_end - crop_start_seconds}, controls),
                                        "fine")
            fine_control_plan = (build_control_plan(fine_request, controls)
                                 if use_companion_plans else None)
            fine = {"stage": "fine_generation", "provider": fine_provider,
                    "model": fine_model, "source_request_id": coarse_request["request_id"],
                    "request": fine_request}
        result = {"schema": pipeline_schema, "project_id": self.project_id,
                  "stages": [coarse, crop, supplement, assessment], "fine_request": fine,
                  "retry_history": ([assessment["retry_stage"]] if assessment["retry_stage"] else [])}
        if admission_record is not None:
            result["generation_admission"] = admission_record
        if use_companion_plans:
            result["control_plans"] = [{"stage": "coarse_generation", "plan": coarse_control_plan}]
            if fine_control_plan is not None:
                result["control_plans"].append({"stage": "fine_generation", "plan": fine_control_plan})
        # The planner and executor share the same semantic boundary.  This
        # catches an accidental builder regression at its source and ensures a
        # caller sees the exact immutable shape that execution will later
        # accept; the validator is pure and does not contact a provider.
        return validate_video_pipeline(result)

    @staticmethod
    def _validate_route(provider: str, model: str) -> None:
        supported = {"aliyun": {"wan"}, "kling": {"kling-video"}}
        if (not isinstance(provider, str) or not isinstance(model, str)
                or provider not in supported or model not in supported[provider]):
            raise ValueError("provider route is invalid")

    @classmethod
    def _validate_missing_segments(cls, segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Normalize supplement intents without pretending to render media."""
        normalized = []
        for index, segment in enumerate(segments):
            if not isinstance(segment, dict):
                raise ValueError("missing segment must be an object")
            purpose = str(segment.get("purpose", "")).strip()
            duration = segment.get("duration_seconds")
            if not purpose or not isinstance(duration, (int, float)) or isinstance(duration, bool):
                raise ValueError("missing segment requires purpose and duration_seconds")
            if duration <= 0 or duration > 30:
                raise ValueError("supplement duration must be between 0 and 30 seconds")
            normalized.append({"segment_id": str(segment.get("segment_id", f"supplement_{index + 1}")),
                               "purpose": purpose, "duration_seconds": float(duration),
                               "story_spans": cls._validate_segment_spans(segment.get("story_spans", [])),
                               "acceptance": str(segment.get("acceptance", "动作连续且无视觉伪影"))})
        return normalized

    @staticmethod
    def _validate_segment_spans(spans: Any) -> list[str]:
        if not isinstance(spans, list) or any(not isinstance(span, str) or not span.strip() for span in spans):
            raise ValueError("segment story_spans must be a list of non-blank strings")
        return list(spans)

    def _append(self, image_artifact_ref: str, story_spans: list[str], prompt: str,
                generation_tier: str | None = None):
        self._validate_ref(image_artifact_ref)
        self._validate_spans(story_spans)
        request = {"schema": "video-generation-request/v1", "project_id": self.project_id,
                   "image_artifact_ref": image_artifact_ref, "story_spans": list(story_spans),
                   "prompt": prompt,
                   "request_id": f"vid_{uuid4().hex}"}
        if generation_tier is not None:
            request["generation_tier"] = generation_tier
        normalized = normalize_rust_video_request(request)
        self._requests.append(deepcopy(normalized))
        return deepcopy(normalized)

    @staticmethod
    def _validate_spans(story_spans: list[str]) -> None:
        if not story_spans or any(not span.strip() for span in story_spans):
            raise ValueError("story_spans must contain at least one non-blank span")

    @staticmethod
    def _validate_ref(value: str) -> None:
        prefix = "artifact://sha256/"
        if not value.startswith(prefix) or len(value) != len(prefix) + 64:
            raise ValueError("image_artifact_ref must be content-addressed")
        if any(char not in "0123456789abcdef" for char in value[len(prefix):]):
            raise ValueError("image_artifact_ref digest must be lowercase hexadecimal")

    @staticmethod
    def _compose(shot: dict[str, Any], controls: dict[str, Any] | None = None) -> str:
        control_text = ""
        if controls and controls.get("scene_control_bundle"):
            # Keep the prompt's contract marker aligned with the bundle that
            # is actually attached to the request.  v2 carries evidence and
            # applicability semantics; labelling it as v1 would hide those
            # guarantees from downstream prompt consumers.
            scene_schema = controls["scene_control_bundle"].get(
                "schema", "scene-control-bundle/v1"
            )
            control_text += (
                f"；严格遵守 {scene_schema} 中的相机/人物、接触所有权、遮挡身份、"
                "连续性和对白约束"
            )
        if controls and controls.get("action_control_bundle"):
            control_text += "；严格遵守 action-control-bundle/v1 的关键帧、轨迹、阶段和硬约束"
        return (f"基于输入定帧；景别：{shot.get('framing', '中近景')}；"
                f"镜头运动：{shot.get('motion', '缓慢推近')}；"
                f"时长 {shot.get('duration_seconds', 5)} 秒；"
                f"动作：{shot.get('action', '人物完成一个有因果意义的动作')}；"
                f"情绪变化：{shot.get('emotion', '情绪自然递进')}；"
                f"衔接：{shot.get('continuity', '保持人物身份、服装和光线连续')}；"
                f"负面约束：{shot.get('negative', '无闪烁、无跳帧、无肢体畸变、无文字水印')}。{control_text}")

    @staticmethod
    def _validate_controls(scene_control_bundle, action_control_bundle):
        result = {}
        if scene_control_bundle is not None:
            result["scene_control_bundle"] = validate_scene_control_bundle(scene_control_bundle)
        if action_control_bundle is not None:
            result["action_control_bundle"] = validate_action_control_bundle(action_control_bundle)
        return result

    @staticmethod
    def _set_earliest_retry_stage(assessment: dict[str, Any], candidate: str | None) -> None:
        if candidate is None:
            return
        order = {"coarse_generation": 0, "crop": 1, "supplement": 2, "action_translation": 3}
        current = assessment.get("retry_stage")
        if current is None or order[candidate] < order[current]:
            assessment["retry_stage"] = candidate

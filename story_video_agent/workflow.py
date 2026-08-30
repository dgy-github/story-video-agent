from __future__ import annotations

from typing import Any
from uuid import uuid4

from .quality import assess_video_quality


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
                      shot: dict[str, Any]) -> dict[str, Any]:
        return self._append(image_artifact_ref, story_spans, self._compose(shot))

    def build_pipeline(self, image_artifact_ref: str, story_spans: list[str],
                       shot: dict[str, Any], *, coarse_duration_seconds: int = 5,
                       crop_start_seconds: int = 0, crop_end_seconds: int | None = None,
                       missing_segments: list[dict[str, Any]] | None = None,
                       quality: dict[str, Any] | None = None,
                       coarse_provider: str = "aliyun",
                       coarse_model: str = "wan",
                       fine_provider: str = "kling",
                       fine_model: str = "kling-video") -> dict[str, Any]:
        self._validate_ref(image_artifact_ref)
        self._validate_spans(story_spans)
        self._validate_route(coarse_provider, coarse_model)
        self._validate_route(fine_provider, fine_model)
        if coarse_duration_seconds < 1 or crop_start_seconds < 0:
            raise ValueError("invalid coarse duration or crop start")
        crop_end = crop_end_seconds or coarse_duration_seconds
        if crop_end <= crop_start_seconds or crop_end > coarse_duration_seconds:
            raise ValueError("crop range must be inside coarse duration")
        supplements = self._validate_missing_segments(missing_segments or [])
        coarse_request = self._append(image_artifact_ref, story_spans,
                                      self._compose({**shot, "duration_seconds": coarse_duration_seconds}),
                                      "coarse")
        coarse = {"stage": "coarse_generation", "provider": coarse_provider,
                  "model": coarse_model, "request": coarse_request}
        crop = {"stage": "crop", "source_request_id": coarse_request["request_id"],
                "start_seconds": crop_start_seconds, "end_seconds": crop_end}
        supplement = {"stage": "supplement", "source_request_id": coarse_request["request_id"],
                      "segments": supplements}
        assessment = {"stage": "quality_assessment", **assess_video_quality(quality),
                      "source_request_id": coarse_request["request_id"]}
        fine = None
        if assessment["passed"]:
            fine_request = self._append(image_artifact_ref, story_spans,
                                        self._compose({**shot, "duration_seconds": crop_end - crop_start_seconds}),
                                        "fine")
            fine = {"stage": "fine_generation", "provider": fine_provider,
                    "model": fine_model, "source_request_id": coarse_request["request_id"],
                    "request": fine_request}
        return {"schema": "video-generation-pipeline/v1", "project_id": self.project_id,
                "stages": [coarse, crop, supplement, assessment], "fine_request": fine}

    @staticmethod
    def _validate_route(provider: str, model: str) -> None:
        if not provider.strip() or not model.strip() or len(provider) > 64 or len(model) > 128:
            raise ValueError("provider route is invalid")

    @staticmethod
    def _validate_missing_segments(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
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
                               "story_spans": list(segment.get("story_spans", [])),
                               "acceptance": str(segment.get("acceptance", "动作连续且无视觉伪影"))})
        return normalized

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
        self._requests.append(request)
        return dict(request)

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
    def _compose(shot: dict[str, Any]) -> str:
        return (f"基于输入定帧；景别：{shot.get('framing', '中近景')}；"
                f"镜头运动：{shot.get('motion', '缓慢推近')}；"
                f"时长 {shot.get('duration_seconds', 5)} 秒；"
                f"动作：{shot.get('action', '人物完成一个有因果意义的动作')}；"
                f"情绪变化：{shot.get('emotion', '情绪自然递进')}；"
                f"衔接：{shot.get('continuity', '保持人物身份、服装和光线连续')}；"
                f"负面约束：{shot.get('negative', '无闪烁、无跳帧、无肢体畸变、无文字水印')}。")

from __future__ import annotations

from typing import Any
from uuid import uuid4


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
        return self._append("coarse_generation", image_artifact_ref, story_spans,
                            self._compose(shot), shot)

    def build_pipeline(self, image_artifact_ref: str, story_spans: list[str],
                       shot: dict[str, Any], *, coarse_duration_seconds: int = 5,
                       crop_start_seconds: int = 0, crop_end_seconds: int | None = None,
                       missing_segments: list[dict[str, Any]] | None = None,
                       quality: dict[str, Any] | None = None) -> dict[str, Any]:
        self._validate_ref(image_artifact_ref)
        self._validate_spans(story_spans)
        if coarse_duration_seconds < 1 or crop_start_seconds < 0:
            raise ValueError("invalid coarse duration or crop start")
        crop_end = crop_end_seconds or coarse_duration_seconds
        if crop_end <= crop_start_seconds or crop_end > coarse_duration_seconds:
            raise ValueError("crop range must be inside coarse duration")
        coarse = self._append("coarse_generation", image_artifact_ref, story_spans,
                              self._compose({**shot, "duration_seconds": coarse_duration_seconds}), shot)
        crop = {"stage": "crop", "source_request_id": coarse["request_id"],
                "start_seconds": crop_start_seconds, "end_seconds": crop_end}
        supplement = {"stage": "supplement", "source_request_id": coarse["request_id"],
                      "segments": list(missing_segments or [])}
        metrics = dict(quality or {})
        assessment = {"stage": "quality_assessment", "passed": bool(
            metrics.get("passed", metrics.get("score", 1) >= 0.8)), "metrics": metrics,
            "source_request_id": coarse["request_id"]}
        fine = None
        if assessment["passed"]:
            fine = self._append("fine_generation", image_artifact_ref, story_spans,
                                self._compose({**shot, "duration_seconds": crop_end - crop_start_seconds}),
                                shot, source_request_id=coarse["request_id"])
        return {"schema": "video-generation-pipeline/v1", "project_id": self.project_id,
                "stages": [coarse, crop, supplement, assessment], "fine_request": fine}

    def _append(self, stage: str, image_artifact_ref: str, story_spans: list[str],
                prompt: str, shot: dict[str, Any], source_request_id: str | None = None):
        self._validate_ref(image_artifact_ref)
        self._validate_spans(story_spans)
        request = {"schema": "video-generation-request/v1", "project_id": self.project_id,
                   "image_artifact_ref": image_artifact_ref, "story_spans": list(story_spans),
                   "prompt": prompt, "stage": stage, "shot": dict(shot),
                   "request_id": f"vid_{uuid4().hex}"}
        if source_request_id:
            request["source_request_id"] = source_request_id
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
        return (f"基于输入定帧；{shot.get('motion', '缓慢推近')}；时长 "
                f"{shot.get('duration_seconds', 5)} 秒；动作："
                f"{shot.get('action', '人物完成一个有因果意义的动作')}。")

import json
import sys
import unittest
from pathlib import Path

import jsonschema

sys.path.insert(0, str(Path(__file__).parents[1]))

from story_video_agent import VideoPromptWorkflow


class VideoWorkflowTests(unittest.TestCase):
    def test_request_uses_immutable_image_and_story_spans(self):
        workflow = VideoPromptWorkflow("video-project-1")
        request = workflow.build_request(
            "artifact://sha256/" + "a" * 64,
            ["story-package/episodes/1/scenes/2"],
            {"motion": "横向跟拍", "action": "角色转身离开"},
        )
        self.assertEqual(request["schema"], "video-generation-request/v1")
        self.assertEqual(len(workflow.requests), 1)
        self.assertIn("横向跟拍", request["prompt"])
        schema_path = Path(__file__).parents[1] / "contracts/media-agent/video-generation-request-v1.json"
        jsonschema.Draft202012Validator(json.loads(schema_path.read_text(encoding="utf-8"))).validate(request)

    def test_untrusted_paths_and_missing_story_spans_fail_closed(self):
        workflow = VideoPromptWorkflow("video-project-1")
        with self.assertRaises(ValueError):
            workflow.build_request("C:/secret/image.png", ["scene:1"], {})
        with self.assertRaises(ValueError):
            workflow.build_request("artifact://sha256/" + "a" * 64, [], {})

    def test_prompt_carries_shot_emotion_continuity_and_negative_constraints(self):
        request = VideoPromptWorkflow("video-project-1").build_request(
            "artifact://sha256/" + "a" * 64, ["scene:1"],
            {"framing": "特写", "emotion": "迟疑转为决绝", "continuity": "红围巾保持在左肩",
             "negative": "无闪烁、无跳帧"})
        for expected in ("特写", "迟疑转为决绝", "红围巾保持在左肩", "无闪烁、无跳帧"):
            self.assertIn(expected, request["prompt"])

    def test_pipeline_requires_quality_gate_before_fine_generation(self):
        workflow = VideoPromptWorkflow("video-project-1")
        result = workflow.build_pipeline("artifact://sha256/" + "a" * 64,
                                         ["scene:1"], {"motion": "跟拍"},
                                         quality={"story_alignment": .9, "identity_consistency": .9,
                                                  "motion_quality": .9, "continuity": .9, "artifact_free": .9})
        self.assertEqual([stage["stage"] for stage in result["stages"]],
                         ["coarse_generation", "crop", "supplement", "quality_assessment"])
        self.assertEqual(result["fine_request"]["stage"], "fine_generation")
        self.assertEqual(result["stages"][0]["provider"], "aliyun")
        self.assertEqual(result["fine_request"]["provider"], "kling")
        self.assertEqual(result["stages"][0]["request"]["generation_tier"], "coarse")
        self.assertEqual(result["fine_request"]["request"]["generation_tier"], "fine")
        schema_path = Path(__file__).parents[1] / "contracts/media-agent/video-generation-request-v1.json"
        validator = jsonschema.Draft202012Validator(json.loads(schema_path.read_text(encoding="utf-8")))
        validator.validate(result["stages"][0]["request"])
        validator.validate(result["fine_request"]["request"])
        pipeline_schema = Path(__file__).parents[1] / "contracts/media-agent/video-generation-pipeline-v1.json"
        jsonschema.Draft202012Validator(
            json.loads(pipeline_schema.read_text(encoding="utf-8"))
        ).validate(result)

    def test_pipeline_stops_when_quality_fails(self):
        result = VideoPromptWorkflow("video-project-1").build_pipeline(
            "artifact://sha256/" + "a" * 64, ["scene:1"], {}, quality={"score": 0.5})
        self.assertIsNone(result["fine_request"])

    def test_pipeline_fails_closed_without_quality_metrics(self):
        result = VideoPromptWorkflow("video-project-1").build_pipeline(
            "artifact://sha256/" + "a" * 64, ["scene:1"], {})
        self.assertIsNone(result["fine_request"])
        self.assertTrue(result["stages"][-1]["failures"])

    def test_quality_failure_selects_the_earliest_repair_stage(self):
        result = VideoPromptWorkflow("video-project-1").build_pipeline(
            "artifact://sha256/" + "a" * 64, ["scene:1"], {},
            quality={"story_alignment": .5, "identity_consistency": .9,
                     "motion_quality": .9, "continuity": .9, "artifact_free": .9},
        )
        self.assertEqual(result["stages"][-1]["retry_stage"], "crop")
        result = VideoPromptWorkflow("video-project-1").build_pipeline(
            "artifact://sha256/" + "a" * 64, ["scene:1"], {},
            quality={"story_alignment": .9, "identity_consistency": .5,
                     "motion_quality": .9, "continuity": .9, "artifact_free": .9},
        )
        self.assertEqual(result["stages"][-1]["retry_stage"], "coarse_generation")

    def test_supplement_plan_is_typed_and_invalid_segments_fail_closed(self):
        workflow = VideoPromptWorkflow("video-project-1")
        result = workflow.build_pipeline(
            "artifact://sha256/" + "a" * 64, ["scene:1"], {},
            missing_segments=[{"purpose": "补一个关门动作", "duration_seconds": 2,
                               "story_spans": ["scene:1:beat:3"]}],
        )
        supplement = result["stages"][2]["segments"][0]
        self.assertEqual(supplement["segment_id"], "supplement_1")
        self.assertEqual(supplement["duration_seconds"], 2.0)
        with self.assertRaises(ValueError):
            workflow.build_pipeline("artifact://sha256/" + "a" * 64, ["scene:1"], {},
                                    missing_segments=[{"purpose": "", "duration_seconds": 2}])

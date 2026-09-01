import json
import math
import sys
import unittest
from pathlib import Path

import jsonschema
from referencing import Registry, Resource

sys.path.insert(0, str(Path(__file__).parents[1]))

from story_video_agent import VideoPromptWorkflow, build_scene_control_bundle, generate_action_bundle
from story_video_agent.action_units import classic_action_unit, FIDELITY_WEIGHTS


class VideoWorkflowTests(unittest.TestCase):
    @staticmethod
    def contract_validator(name: str):
        """Resolve local contract refs without reaching the placeholder schema host."""
        contracts = Path(__file__).parents[1] / "contracts/media-agent"
        resources = []
        for path in contracts.glob("*.json"):
            schema = json.loads(path.read_text(encoding="utf-8"))
            if "$id" in schema:
                resources.append((schema["$id"], Resource.from_contents(schema)))
        root = json.loads((contracts / name).read_text(encoding="utf-8"))
        return jsonschema.Draft202012Validator(root, registry=Registry().with_resources(resources))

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
        self.contract_validator("video-generation-request-v1.json").validate(request)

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
        validator = self.contract_validator("video-generation-request-v1.json")
        validator.validate(result["stages"][0]["request"])
        validator.validate(result["fine_request"]["request"])
        self.contract_validator("video-generation-pipeline-v1.json").validate(result)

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

    def test_routes_durations_and_types_fail_closed(self):
        workflow = VideoPromptWorkflow("video-project-1")
        ref = "artifact://sha256/" + "a" * 64
        with self.assertRaises(ValueError):
            workflow.build_pipeline(ref, ["scene:1"], {}, coarse_provider="other")
        for bad_duration in (True, math.nan, math.inf, 0):
            with self.assertRaises(ValueError):
                workflow.build_pipeline(ref, ["scene:1"], {}, coarse_duration_seconds=bad_duration)
        with self.assertRaises(ValueError):
            workflow.build_request(ref, ["scene:1"], [])

    def test_invalid_segment_spans_fail_closed(self):
        workflow = VideoPromptWorkflow("video-project-1")
        ref = "artifact://sha256/" + "a" * 64
        for spans in ("scene:1", [""], [1]):
            with self.assertRaises(ValueError):
                workflow.build_pipeline(ref, ["scene:1"], {}, missing_segments=[
                    {"purpose": "补动作", "duration_seconds": 1, "story_spans": spans}
                ])

    def test_action_unit_gate_blocks_fine_generation(self):
        video_metrics = {name: .9 for name in ("story_alignment", "identity_consistency", "motion_quality", "continuity", "artifact_free")}
        action_metrics = {name: .9 for name in FIDELITY_WEIGHTS}
        result = VideoPromptWorkflow("p1").build_pipeline(
            "artifact://sha256/" + "a"*64, ["scene:1"], {}, quality=video_metrics,
            action_unit=classic_action_unit("turn_and_leave_v1"), action_metrics=action_metrics,
            action_violations=["mirrored_direction"])
        self.assertIsNone(result["fine_request"])
        self.assertEqual(result["stages"][-1]["retry_stage"], "action_translation")
        self.assertEqual(result["retry_history"], ["action_translation"])
        self.assertEqual(result["schema"], "video-generation-pipeline/v2")
        self.assertEqual([entry["stage"] for entry in result["control_plans"]], ["coarse_generation"])
        self.contract_validator("video-generation-pipeline-v2.json").validate(result)

    def test_control_bundles_use_hash_bound_companion_plans(self):
        scene = build_scene_control_bundle(
            camera=[{"x": 0, "y": 0}], actor=[{"x": 0, "y": 0}], ownership_events=[],
            interaction_events=[], occlusion_track=[], previous_shot={}, current_shot={},
            dialogue_events=[], face_events=[],
        )
        action = generate_action_bundle("turn_and_leave_v1")
        metrics = {name: .9 for name in ("story_alignment", "identity_consistency", "motion_quality", "continuity", "artifact_free")}
        action_metrics = {name: .9 for name in FIDELITY_WEIGHTS}
        result = VideoPromptWorkflow("p1").build_pipeline(
            "artifact://sha256/" + "a" * 64, ["scene:1"], {}, quality=metrics,
            action_metrics=action_metrics, scene_control_bundle=scene, action_control_bundle=action,
        )
        coarse = result["stages"][0]["request"]
        self.assertEqual(result["schema"], "video-generation-pipeline/v2")
        self.assertNotIn("scene_control_bundle", coarse)
        self.assertNotIn("action_control_bundle", coarse)
        self.assertIn("action-control-bundle/v1", coarse["prompt"])
        self.assertIsNotNone(result["fine_request"])
        plans = {entry["stage"]: entry["plan"] for entry in result["control_plans"]}
        self.assertEqual(set(plans), {"coarse_generation", "fine_generation"})
        self.assertEqual(plans["coarse_generation"]["request_id"], coarse["request_id"])
        self.assertEqual(plans["fine_generation"]["request_id"], result["fine_request"]["request"]["request_id"])
        self.assertEqual(plans["coarse_generation"]["controls"]["scene_control_bundle"]["schema"], "scene-control-bundle/v1")
        self.assertEqual(plans["coarse_generation"]["controls"]["action_control_bundle"]["schema"], "action-control-bundle/v1")
        self.contract_validator("video-generation-request-v1.json").validate(coarse)
        self.contract_validator("video-generation-pipeline-v2.json").validate(result)

    def test_scene_constraint_or_missing_action_metrics_blocks_fine_generation(self):
        scene = build_scene_control_bundle(
            camera=[{"x": 0, "y": 0}], actor=[{"x": 0, "y": 0}], ownership_events=[],
            interaction_events=[], occlusion_track=[], previous_shot={"facing_direction": "right"},
            current_shot={"facing_direction": "left"}, dialogue_events=[], face_events=[],
        )
        metrics = {name: .9 for name in ("story_alignment", "identity_consistency", "motion_quality", "continuity", "artifact_free")}
        result = VideoPromptWorkflow("p1").build_pipeline(
            "artifact://sha256/" + "a" * 64, ["scene:1"], {}, quality=metrics,
            scene_control_bundle=scene,
        )
        self.assertIsNone(result["fine_request"])
        self.assertEqual(result["stages"][-1]["retry_stage"], "coarse_generation")
        result = VideoPromptWorkflow("p1").build_pipeline(
            "artifact://sha256/" + "a" * 64, ["scene:1"], {}, quality=metrics,
            action_control_bundle=generate_action_bundle("sit_down_v1"),
        )
        self.assertIsNone(result["fine_request"])
        self.assertEqual(result["stages"][-1]["retry_stage"], "action_translation")

    def test_raw_observations_are_converted_and_carried_by_the_pipeline(self):
        def payload(kind, source, data):
            return {"schema": f"{kind}-observation/v1", "source": source, "confidence": .9, "data": data,
                    "evidence_refs": [{"artifact_ref": "artifact://sha256/" + "a" * 64,
                                        "start_seconds": 0, "end_seconds": 1, "story_span": "scene:1"}]}
        observations = {
            "pose": payload("pose", "mediapipe", [
                {"time_seconds": 0, "joints": {"hip_l": [0, 0], "hip_r": [.2, 0]}},
                {"time_seconds": 1, "joints": {"hip_l": [.3, 0], "hip_r": [.5, 0]}},
            ]),
            "objects": payload("object", "yolo", []),
            "occlusion": payload("occlusion", "bytetrack", []),
            "face": payload("face", "insightface", []),
            "asr": payload("asr", "whisper", []),
        }
        metrics = {name: .9 for name in ("story_alignment", "identity_consistency", "motion_quality", "continuity", "artifact_free")}
        result = VideoPromptWorkflow("p1").build_pipeline(
            "artifact://sha256/" + "a" * 64, ["scene:1"],
            {"motion": "固定镜头", "facing_direction": "right", "evidence_refs": [{"artifact_ref": "artifact://sha256/" + "a" * 64, "start_seconds": 0, "end_seconds": 1}]},
            quality=metrics, observations=observations,
            scene_requirements={
                "camera_actor": "required", "ownership": "not_applicable",
                "interaction": "not_applicable", "occlusion": "not_applicable",
                "continuity": "required", "dialogue": "not_applicable", "face": "not_applicable",
            },
            previous_shot={"facing_direction": "right", "evidence_refs": [{"artifact_ref": "artifact://sha256/" + "a" * 64, "start_seconds": 0, "end_seconds": 1}]},
        )
        self.assertEqual(result["schema"], "video-generation-pipeline/v2")
        plans = {entry["stage"]: entry["plan"] for entry in result["control_plans"]}
        scene = plans["coarse_generation"]["controls"]["scene_control_bundle"]
        self.assertEqual(scene["schema"], "scene-control-bundle/v2")
        self.assertIn("scene-control-bundle/v2", result["stages"][0]["request"]["prompt"])
        self.assertEqual(scene["observation_provenance"]["asr"]["source"], "whisper")
        self.assertEqual(scene["camera_actor"]["camera_track"][0]["x"], 0.0)
        self.assertIsNotNone(result["fine_request"])
        self.contract_validator("video-generation-request-v1.json").validate(
            result["stages"][0]["request"])
        self.contract_validator("video-generation-pipeline-v2.json").validate(result)

    def test_direct_controlled_request_returns_a_companion_plan(self):
        scene = build_scene_control_bundle(
            camera=[{"x": 0, "y": 0}], actor=[{"x": 0, "y": 0}], ownership_events=[],
            interaction_events=[], occlusion_track=[], previous_shot={}, current_shot={},
            dialogue_events=[], face_events=[],
        )
        workflow = VideoPromptWorkflow("p1")
        with self.assertRaises(ValueError):
            workflow.build_request("artifact://sha256/" + "a" * 64, ["scene:1"], {},
                                   scene_control_bundle=scene)
        controlled = workflow.build_request_with_controls(
            "artifact://sha256/" + "a" * 64, ["scene:1"], {}, scene_control_bundle=scene,
        )
        self.assertEqual(set(controlled), {"request", "control_plan"})
        self.assertNotIn("scene_control_bundle", controlled["request"])
        self.assertEqual(controlled["control_plan"]["request_id"], controlled["request"]["request_id"])
        self.contract_validator("video-generation-request-v1.json").validate(controlled["request"])
        self.contract_validator("video-generation-control-plan-v1.json").validate(controlled["control_plan"])

    def test_explicit_v2_requires_an_actual_control_bundle(self):
        with self.assertRaises(ValueError):
            VideoPromptWorkflow("p1").build_pipeline_v2(
                "artifact://sha256/" + "a" * 64, ["scene:1"], {},
            )

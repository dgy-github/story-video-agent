import copy
import math
import unittest

from story_video_agent.action_generator import generate_action_bundle
from story_video_agent.control_plan import (
    RUST_VIDEO_REQUEST_FIELDS,
    build_control_plan,
    canonical_json_sha256,
    normalize_rust_video_request,
    required_control_schemas,
    validate_control_plan,
    validate_pipeline_control_plans,
)
from story_video_agent.scene_constraints import build_scene_control_bundle
from story_video_agent.workflow import VideoPromptWorkflow


REF = "artifact://sha256/" + "a" * 64
REQUEST = {
    "schema": "video-generation-request/v1",
    "request_id": "vid_" + "b" * 32,
    "project_id": "project_1",
    "image_artifact_ref": REF,
    "story_spans": ["story-package/scene-1"],
    "prompt": "镜头缓慢推近",
    "generation_tier": "coarse",
}


def scene_bundle():
    return build_scene_control_bundle(
        camera=[{"x": 0, "y": 0}],
        actor=[{"x": 0, "y": 0}],
        ownership_events=[],
        interaction_events=[],
        occlusion_track=[],
        previous_shot={},
        current_shot={},
        dialogue_events=[],
        face_events=[],
    )


class ControlPlanTests(unittest.TestCase):
    def test_request_fields_match_closed_rust_v1_shape(self):
        self.assertEqual(
            RUST_VIDEO_REQUEST_FIELDS,
            {
                "schema",
                "request_id",
                "project_id",
                "image_artifact_ref",
                "story_spans",
                "prompt",
                "generation_tier",
            },
        )
        normalized = normalize_rust_video_request({key: REQUEST[key] for key in RUST_VIDEO_REQUEST_FIELDS})
        self.assertEqual(normalized, REQUEST)

    def test_canonical_hash_is_stable_and_rejects_non_standard_json(self):
        first = {"z": [1, "中文"], "a": {"b": 2, "a": 1}}
        second = {"a": {"a": 1, "b": 2}, "z": [1, "中文"]}
        self.assertEqual(canonical_json_sha256(first), canonical_json_sha256(second))
        for value in (float("nan"), float("inf"), {"bad": {1, 2}}, b"bytes"):
            with self.subTest(value=repr(value)), self.assertRaises(ValueError):
                canonical_json_sha256(value)

    def test_invalid_rust_requests_fail_closed(self):
        invalid = [
            {"extra": True},
            {**REQUEST, "unexpected": True},
            {**REQUEST, "schema": "video-generation-request/v2"},
            {**REQUEST, "request_id": "vid_" + "A" * 32},
            {**REQUEST, "project_id": "中文"},
            {**REQUEST, "project_id": "x" * 97},
            {**REQUEST, "image_artifact_ref": "C:/image.mp4"},
            {**REQUEST, "story_spans": []},
            {**REQUEST, "story_spans": ["x" * 513]},
            {**REQUEST, "prompt": " "},
            {**REQUEST, "prompt": "x" * 20_001},
            {**REQUEST, "generation_tier": "turbo"},
            {**REQUEST, "generation_tier": True},
        ]
        for request in invalid:
            with self.subTest(request=request):
                with self.assertRaises(ValueError):
                    normalize_rust_video_request(request)

    def test_utf8_limits_match_rust_byte_limits(self):
        self.assertEqual(
            normalize_rust_video_request({**REQUEST, "prompt": "é" * 10_000})["prompt"],
            "é" * 10_000,
        )
        with self.assertRaises(ValueError):
            normalize_rust_video_request({**REQUEST, "prompt": "é" * 10_001})

    def test_scene_action_and_combined_plans_are_hash_bound(self):
        cases = [
            ({"scene_control_bundle": scene_bundle()}, ["scene-control-bundle/v1"]),
            ({"action_control_bundle": generate_action_bundle("sit_down_v1")}, ["action-control-bundle/v1"]),
            (
                {
                    "scene_control_bundle": scene_bundle(),
                    "action_control_bundle": generate_action_bundle("sit_down_v1"),
                },
                ["action-control-bundle/v1", "scene-control-bundle/v1"],
            ),
        ]
        for controls, expected_schemas in cases:
            with self.subTest(expected_schemas=expected_schemas):
                plan = build_control_plan(REQUEST, controls)
                self.assertEqual(plan["schema"], "video-generation-control-plan/v1")
                self.assertTrue(plan["enforcement_required"])
                self.assertEqual(required_control_schemas(plan), expected_schemas)
                self.assertEqual(validate_control_plan(plan, REQUEST), plan)

    def test_empty_or_unknown_controls_fail_closed(self):
        for controls in ({}, {"other": {}}, {"scene_control_bundle": None}):
            with self.subTest(controls=controls), self.assertRaises(ValueError):
                build_control_plan(REQUEST, controls)

    def test_request_or_controls_tampering_is_rejected(self):
        plan = build_control_plan(REQUEST, {"action_control_bundle": generate_action_bundle("sit_down_v1")})
        tampered_request = copy.deepcopy(REQUEST)
        tampered_request["prompt"] = "镜头突然改变"
        with self.assertRaises(ValueError):
            validate_control_plan(plan, tampered_request)

        tampered_plan = copy.deepcopy(plan)
        tampered_plan["controls"]["action_control_bundle"]["sample_fps"] = 1
        with self.assertRaises(ValueError):
            validate_control_plan(tampered_plan, REQUEST)

        tampered_plan = copy.deepcopy(plan)
        tampered_plan["controls_sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            required_control_schemas(tampered_plan)

    def test_plan_shape_and_request_binding_are_strict(self):
        plan = build_control_plan(REQUEST, {"scene_control_bundle": scene_bundle()})
        for field in ("schema", "request_id", "request_sha256", "controls_sha256", "enforcement_required", "controls"):
            broken = copy.deepcopy(plan)
            broken.pop(field)
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_control_plan(broken, REQUEST)
        broken = copy.deepcopy(plan)
        broken["enforcement_required"] = 1
        with self.assertRaises(ValueError):
            validate_control_plan(broken, REQUEST)

    def test_pipeline_plans_cover_each_generation_request_and_fail_closed(self):
        metrics = {name: .9 for name in (
            "story_alignment", "identity_consistency", "motion_quality", "continuity", "artifact_free",
        )}
        pipeline = VideoPromptWorkflow("project_1").build_pipeline_v2(
            REF, ["story-package/scene-1"], {}, quality=metrics,
            scene_control_bundle=scene_bundle(),
        )
        plans = validate_pipeline_control_plans(pipeline)
        self.assertEqual(set(plans), {"coarse_generation", "fine_generation"})
        self.assertEqual(
            plans["coarse_generation"]["request_id"],
            pipeline["stages"][0]["request"]["request_id"],
        )

        missing = copy.deepcopy(pipeline)
        missing["control_plans"].pop()
        with self.assertRaises(ValueError):
            validate_pipeline_control_plans(missing)

        duplicate = copy.deepcopy(pipeline)
        duplicate["control_plans"].append(copy.deepcopy(duplicate["control_plans"][0]))
        with self.assertRaises(ValueError):
            validate_pipeline_control_plans(duplicate)

        tampered = copy.deepcopy(pipeline)
        tampered["stages"][0]["request"]["prompt"] = "a different request"
        with self.assertRaises(ValueError):
            validate_pipeline_control_plans(tampered)


if __name__ == "__main__":
    unittest.main()

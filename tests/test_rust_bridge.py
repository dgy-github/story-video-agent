import json
import unittest
from pathlib import Path
import jsonschema
from referencing import Registry, Resource
from story_video_agent import VideoPromptWorkflow, build_scene_control_bundle
from story_video_agent.action_generator import generate_action_bundle
from story_video_agent.rust_bridge import (
    append_generation_request,
    CONTROL_PLAN_CAPABILITY,
    normalize_gateway_task_status,
    prepare_rust_execution,
)

class RustBridgeTests(unittest.TestCase):
    @staticmethod
    def contract_validator(name):
        contracts = Path(__file__).parents[1] / "contracts/media-agent"
        resources = []
        for path in contracts.glob("*.json"):
            schema = json.loads(path.read_text(encoding="utf-8"))
            if "$id" in schema:
                resources.append((schema["$id"], Resource.from_contents(schema)))
        root = json.loads((contracts / name).read_text(encoding="utf-8"))
        return jsonschema.Draft202012Validator(root, registry=Registry().with_resources(resources))

    @staticmethod
    def scene_bundle():
        return build_scene_control_bundle(
            camera=[{"x": 0, "y": 0}], actor=[{"x": 0, "y": 0}],
            ownership_events=[], interaction_events=[], occlusion_track=[],
            previous_shot={}, current_shot={}, dialogue_events=[], face_events=[],
        )

    def test_generation_request_matches_capability_contract(self):
        request = VideoPromptWorkflow("p1").build_request("artifact://sha256/" + "a"*64, ["s1"], {})
        envelope = append_generation_request(request)
        schema = json.loads((Path(__file__).parents[1]/"contracts/media-agent/media-project-capability-v1.json").read_text())
        jsonschema.Draft202012Validator(schema).validate(envelope)
        self.assertEqual(envelope["record"]["request_id"], request["request_id"])

    def test_prepare_without_controls_returns_a_closed_ready_request(self):
        request = VideoPromptWorkflow("p1").build_request(
            "artifact://sha256/" + "a" * 64, ["s1"], {}
        )
        prepared = prepare_rust_execution(request)
        self.assertEqual(
            set(prepared),
            {"schema", "state", "request", "control_plan", "reason",
             "required_controls", "missing_capabilities"},
        )
        self.assertEqual(prepared["schema"], "rust-execution-preparation/v1")
        self.assertEqual(prepared["state"], "ready")
        self.assertEqual(prepared["request"], request)
        self.assertIsNone(prepared["control_plan"])
        self.assertIsNone(prepared["reason"])
        self.assertEqual(prepared["required_controls"], [])
        self.assertEqual(prepared["missing_capabilities"], [])
        json.dumps(prepared, allow_nan=False)
        self.contract_validator("rust-execution-preparation-v1.json").validate(prepared)

    def test_controls_are_blocked_without_the_future_runtime_capability(self):
        controlled = VideoPromptWorkflow("p1").build_request_with_controls(
            "artifact://sha256/" + "a" * 64,
            ["s1"],
            {},
            scene_control_bundle=self.scene_bundle(),
            action_control_bundle=generate_action_bundle("sit_down_v1"),
        )
        request = controlled["request"]
        prepared = prepare_rust_execution(
            request, runtime_capabilities=("other/v1",), control_plan=controlled["control_plan"],
        )
        self.assertEqual(prepared["state"], "blocked")
        self.assertIsNone(prepared["request"])
        self.assertEqual(prepared["reason"], "runtime_does_not_support_required_controls")
        self.assertEqual(
            prepared["required_controls"],
            ["action-control-bundle/v1", "scene-control-bundle/v1"],
        )
        self.assertEqual(
            prepared["missing_capabilities"],
            [CONTROL_PLAN_CAPABILITY],
        )
        self.assertEqual(prepared["control_plan"]["request_id"], request["request_id"])
        json.dumps(prepared, allow_nan=False)
        self.contract_validator("rust-execution-preparation-v1.json").validate(prepared)
        self.assertEqual(append_generation_request(request)["record"], request)

    def test_explicit_future_capability_allows_a_companion_control_plan(self):
        controlled = VideoPromptWorkflow("p1").build_request_with_controls(
            "artifact://sha256/" + "a" * 64,
            ["s1"],
            {},
            action_control_bundle=generate_action_bundle("sit_down_v1"),
        )
        request = controlled["request"]
        prepared = prepare_rust_execution(
            request,
            runtime_capabilities=(CONTROL_PLAN_CAPABILITY,),
            control_plan=controlled["control_plan"],
        )
        self.assertEqual(prepared["state"], "ready")
        self.assertNotIn("action_control_bundle", prepared["request"])
        self.assertIsNotNone(prepared["control_plan"])
        self.assertIsNone(prepared["reason"])
        self.assertEqual(prepared["required_controls"], ["action-control-bundle/v1"])
        self.assertEqual(prepared["missing_capabilities"], [])
        self.contract_validator("rust-execution-preparation-v1.json").validate(prepared)

    def test_append_normalizes_and_rejects_invalid_or_embedded_control_requests(self):
        request = VideoPromptWorkflow("p1").build_request(
            "artifact://sha256/" + "a" * 64, ["s1"], {}
        )
        invalid = {**request, "project_id": "项目"}
        with self.assertRaises(ValueError):
            append_generation_request(invalid)
        embedded_controls = {**request, "action_control_bundle": generate_action_bundle("sit_down_v1")}
        with self.assertRaises(ValueError):
            append_generation_request(embedded_controls)
        with self.assertRaises(ValueError):
            prepare_rust_execution(request, runtime_capabilities="video-generation-control-plan/v1")

    def test_async_gateway_status_fails_closed(self):
        self.assertEqual(normalize_gateway_task_status({"schema":"media-gateway-task-status/v1","status":"running"})["status"], "running")
        with self.assertRaises(ValueError): normalize_gateway_task_status({"schema":"media-gateway-task-status/v1","status":"succeeded"})
        with self.assertRaises(ValueError): normalize_gateway_task_status({"schema":"media-gateway-task-status/v1","status":"mystery"})

    def test_timeout_is_a_v1_compatible_failed_status(self):
        payload = {"schema":"media-gateway-task-status/v1", "status":"failed", "error":"timeout"}
        schema = json.loads((Path(__file__).parents[1]/"contracts/media-agent/media-gateway-task-status-v1.json").read_text())
        jsonschema.Draft202012Validator(schema).validate(payload)
        self.assertEqual(normalize_gateway_task_status(payload), payload)
        with self.assertRaises(ValueError):
            normalize_gateway_task_status({"schema":"media-gateway-task-status/v1", "status":"timed_out"})
        with self.assertRaises(ValueError):
            normalize_gateway_task_status({"schema":"media-gateway-task-status/v1", "status":"failed", "error":""})

if __name__ == "__main__": unittest.main()

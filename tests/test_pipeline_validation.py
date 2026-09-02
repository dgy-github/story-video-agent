import copy
import tempfile
import unittest
from pathlib import Path

from story_video_agent.execution import (
    ArtifactStore,
    FakeProvider,
    TrustedCapabilitySimulator,
    cancel_simulated_artifact_pipeline,
    run_simulated_artifact_pipeline,
    run_simulated_pipeline,
)
from story_video_agent.pipeline_validation import validate_video_pipeline
from story_video_agent.workflow import VideoPromptWorkflow

QUALITY = {
    "story_alignment": .9,
    "identity_consistency": .9,
    "motion_quality": .9,
    "continuity": .9,
    "artifact_free": .9,
}


class SimulatedProcessStop(BaseException):
    """Model a process stop that must preserve the pre-I/O checkpoint."""


class CreateThenStopProvider(FakeProvider):
    def create(self, task_id: str) -> None:
        super().create(task_id)
        raise SimulatedProcessStop("stop after provider create")


class PipelineValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = ArtifactStore(self.root / "artifacts")

    def tearDown(self):
        self.temp.cleanup()

    def build_pipeline(self, image_ref: str | None = None, **kwargs):
        return VideoPromptWorkflow("pipeline-validation").build_pipeline(
            image_ref or ("artifact://sha256/" + "a" * 64),
            ["scene:1"], {}, quality=QUALITY, **kwargs,
        )

    def capability(self, provider: FakeProvider):
        return TrustedCapabilitySimulator(
            self.root / "state.json", self.store, provider, price_fen=10,
        )

    def assert_no_execution_side_effects(self, capability, provider):
        self.assertEqual(provider.polls, {})
        self.assertEqual(capability.state["tasks"], {})
        self.assertEqual(capability.state["runs"], {})
        self.assertEqual(capability.state["reserved_fen"], 0)
        self.assertEqual(capability.state["spent_fen"], 0)
        self.assertFalse((self.root / "state.json").exists())

    def test_validator_accepts_builder_output_without_mutating_it(self):
        pipeline = self.build_pipeline(
            missing_segments=[{"purpose": "bridge", "duration_seconds": 1}],
        )
        self.assertEqual(validate_video_pipeline(pipeline), pipeline)
        self.assertIsNot(validate_video_pipeline(pipeline), pipeline)

    def test_validator_rejects_missing_stage_fields_and_broken_links(self):
        missing_crop_start = self.build_pipeline()
        del missing_crop_start["stages"][1]["start_seconds"]

        broken_supplement_link = self.build_pipeline()
        broken_supplement_link["stages"][2]["source_request_id"] = "other-request"

        broken_quality_link = self.build_pipeline()
        broken_quality_link["stages"][3]["source_request_id"] = "other-request"

        for pipeline in (missing_crop_start, broken_supplement_link, broken_quality_link):
            with self.subTest(pipeline=pipeline), self.assertRaises(ValueError):
                validate_video_pipeline(pipeline)

    def test_validator_rejects_fine_request_when_quality_did_not_pass(self):
        failed = VideoPromptWorkflow("pipeline-validation").build_pipeline(
            "artifact://sha256/" + "a" * 64, ["scene:1"], {}, quality={},
        )
        passed = self.build_pipeline()
        failed["fine_request"] = copy.deepcopy(passed["fine_request"])
        failed["fine_request"]["source_request_id"] = failed["stages"][0]["request"]["request_id"]

        with self.assertRaisesRegex(ValueError, "fine_request must be present"):
            validate_video_pipeline(failed)

    def test_fine_request_cannot_switch_immutable_source_inputs_before_execution(self):
        pipeline = self.build_pipeline()
        replacement = VideoPromptWorkflow("pipeline-validation").build_pipeline(
            "artifact://sha256/" + "b" * 64, ["scene:other"], {}, quality=QUALITY,
        )
        pipeline["fine_request"] = replacement["fine_request"]
        pipeline["fine_request"]["source_request_id"] = pipeline["stages"][0]["request"]["request_id"]
        provider = FakeProvider()
        capability = self.capability(provider)

        with self.assertRaisesRegex(ValueError, "fine request image artifact"):
            run_simulated_pipeline(pipeline, capability)

        self.assert_no_execution_side_effects(capability, provider)

    def test_validator_rejects_legacy_unbound_controls(self):
        legacy = self.build_pipeline()
        legacy["scene_control_bundle"] = {}

        with self.assertRaisesRegex(ValueError, "root-level controls require"):
            validate_video_pipeline(legacy)

    def test_custom_action_fidelity_without_structured_bundle_remains_v1_compatible(self):
        custom = {
            "schema": "action-unit/v1", "action_id": "custom_turn",
            "name": "custom turn", "duration_seconds": 5.0,
            "phases": [
                {"start_seconds": 0.0, "end_seconds": 5.0, "action": "turn"},
            ],
            "constraints": ["keep direction"],
        }
        action_metrics = {
            "pose_trajectory": .9, "timing": .9, "spatial_path": .9,
            "contact": .9, "semantics": .9, "camera": .9,
        }
        pipeline = self.build_pipeline(action_unit=custom, action_metrics=action_metrics)

        self.assertEqual(pipeline["schema"], "video-generation-pipeline/v1")
        self.assertIsNotNone(pipeline["fine_request"])
        self.assertEqual(validate_video_pipeline(pipeline), pipeline)

    def test_v2_rejects_fine_control_plan_that_drops_coarse_constraints(self):
        from story_video_agent.action_generator import generate_action_bundle
        from story_video_agent.scene_constraints import build_scene_control_bundle

        scene = build_scene_control_bundle(
            camera=[{"x": 0, "y": 0}], actor=[{"x": 0, "y": 0}],
            ownership_events=[], interaction_events=[], occlusion_track=[],
            previous_shot={}, current_shot={}, dialogue_events=[], face_events=[],
        )
        action = generate_action_bundle("sit_down_v1")
        pipeline = VideoPromptWorkflow("pipeline-validation").build_pipeline_v2(
            "artifact://sha256/" + "a" * 64, ["scene:1"], {},
            quality=QUALITY, scene_control_bundle=scene,
            action_control_bundle=action,
            action_metrics={
                "pose_trajectory": .9, "timing": .9, "spatial_path": .9,
                "contact": .9, "semantics": .9, "camera": .9,
            },
        )
        fine_plan = next(entry["plan"] for entry in pipeline["control_plans"]
                          if entry["stage"] == "fine_generation")
        # Keep the fine plan self-consistent while refining its controls.
        from story_video_agent.control_plan import build_control_plan
        fine_request = pipeline["fine_request"]["request"]
        fine_plan["controls"] = {"action_control_bundle": action}
        replacement = build_control_plan(fine_request, fine_plan["controls"])
        for key, value in replacement.items():
            fine_plan[key] = value

        with self.assertRaisesRegex(ValueError, "coarse and fine control plans"):
            validate_video_pipeline(pipeline)

    def test_v2_rejects_unbound_action_fidelity_metadata(self):
        from story_video_agent.scene_constraints import build_scene_control_bundle

        scene = build_scene_control_bundle(
            camera=[{"x": 0, "y": 0}], actor=[{"x": 0, "y": 0}],
            ownership_events=[], interaction_events=[], occlusion_track=[],
            previous_shot={}, current_shot={}, dialogue_events=[], face_events=[],
        )
        pipeline = VideoPromptWorkflow("pipeline-validation").build_pipeline_v2(
            "artifact://sha256/" + "a" * 64, ["scene:1"], {},
            quality=QUALITY, scene_control_bundle=scene,
        )
        pipeline["stages"][3]["action_fidelity"] = {
            "passed": True, "score": 0.9,
            "metrics": {
                "pose_trajectory": .9, "timing": .9, "spatial_path": .9,
                "contact": .9, "semantics": .9, "camera": .9,
            },
            "failures": [], "hard_failures": [],
            "retry_stage": None, "retry_reason": None,
        }

        with self.assertRaisesRegex(ValueError, "action_fidelity has no corresponding"):
            validate_video_pipeline(pipeline)

    def test_sync_execution_rejects_malformed_pipeline_before_provider_or_state_write(self):
        malformed = self.build_pipeline()
        del malformed["stages"][1]["start_seconds"]
        provider = FakeProvider()
        capability = self.capability(provider)

        with self.assertRaises(ValueError):
            run_simulated_pipeline(malformed, capability)

        self.assert_no_execution_side_effects(capability, provider)

    def test_artifact_execution_rejects_broken_link_before_provider_or_checkpoint_write(self):
        source_ref = self.store.put(b"source-image")
        malformed = self.build_pipeline(source_ref)
        malformed["stages"][3]["source_request_id"] = "other-request"
        provider = FakeProvider()
        capability = self.capability(provider)

        with self.assertRaises(ValueError):
            run_simulated_artifact_pipeline(
                malformed, capability, run_id="invalid-pipeline",
                runtime_capabilities=("video-execution-profile/v1",),
            )

        self.assert_no_execution_side_effects(capability, provider)

    def test_malformed_cancel_request_cannot_write_a_durable_cancel_intent(self):
        source_ref = self.store.put(b"source-image")
        valid = self.build_pipeline(source_ref)
        provider = CreateThenStopProvider()
        capability = self.capability(provider)
        with self.assertRaises(SimulatedProcessStop):
            run_simulated_artifact_pipeline(
                valid, capability, run_id="active-run",
                runtime_capabilities=("video-execution-profile/v1",),
            )

        malformed = copy.deepcopy(valid)
        del malformed["stages"][1]["end_seconds"]
        with self.assertRaises(ValueError):
            cancel_simulated_artifact_pipeline(
                malformed, capability, run_id="active-run",
                runtime_capabilities=("video-execution-profile/v1",),
            )

        self.assertFalse(capability.get_run_checkpoint("active-run")["cancel_requested"])
        request_id = valid["stages"][0]["request"]["request_id"]
        self.assertFalse(capability.state["tasks"][request_id]["cancel_requested"])
        self.assertEqual(provider.cancelled, set())


if __name__ == "__main__":
    unittest.main()

import copy
import json
from pathlib import Path
import tempfile
import unittest

import jsonschema
from referencing import Registry, Resource

from story_video_agent import ArtifactStore, FakeProvider, TrustedCapabilitySimulator, VideoPromptWorkflow
from story_video_agent.artifact_lineage import (
    build_artifact_descriptor,
    build_quality_evidence,
    build_stage_receipt,
    build_video_execution_profile,
    build_video_run,
    quality_evidence_sha256,
    stage_receipt_sha256,
    validate_artifact_descriptor,
    validate_video_run,
)
from story_video_agent.execution import run_simulated_artifact_pipeline
from story_video_agent.control_plan import canonical_json_sha256


def artifact(character: str, mime_type: str) -> dict:
    return build_artifact_descriptor("artifact://sha256/" + character * 64, mime_type)


QUALITY = {
    "story_alignment": 0.9,
    "identity_consistency": 0.9,
    "motion_quality": 0.9,
    "continuity": 0.9,
    "artifact_free": 0.9,
}


class ArtifactLineageTests(unittest.TestCase):
    @staticmethod
    def contract_validator(name: str):
        contracts = Path(__file__).parents[1] / "contracts/media-agent"
        resources = []
        for path in contracts.glob("*.json"):
            schema = json.loads(path.read_text(encoding="utf-8"))
            if "$id" in schema:
                resources.append((schema["$id"], Resource.from_contents(schema)))
        root = json.loads((contracts / name).read_text(encoding="utf-8"))
        return jsonschema.Draft202012Validator(
            root, registry=Registry().with_resources(resources),
        )

    def pipeline(self, *, quality=None):
        return VideoPromptWorkflow("lineage-project").build_pipeline(
            "artifact://sha256/" + "a" * 64,
            ["scene:1"],
            {"motion": "follow"},
            quality=QUALITY if quality is None else quality,
        )

    def _successful_run(self):
        pipeline = self.pipeline()
        source, coarse_video = artifact("a", "image/png"), artifact("b", "video/mp4")
        crop_video, processed_video = artifact("c", "video/mp4"), artifact("d", "video/mp4")
        fine_video = artifact("e", "video/mp4")
        coarse_request = pipeline["stages"][0]["request"]
        fine_request = pipeline["fine_request"]["request"]
        coarse_profile = build_video_execution_profile(
            coarse_request, stage="coarse_generation", profile_id="run1_coarse",
            input_artifacts={"source_image": source},
            route={"provider": "aliyun", "model": "wan"},
        )
        fine_profile = build_video_execution_profile(
            fine_request, stage="fine_generation", profile_id="run1_fine",
            input_artifacts={"source_video": processed_video},
            route={"provider": "kling", "model": "kling-video"},
        )
        coarse = build_stage_receipt(
            receipt_id="run1_coarse_generation", run_id="run1", stage="coarse_generation",
            attempt=1, status="succeeded", parent_receipt_sha256=None,
            input_artifacts=[source], output_artifacts=[coarse_video],
            execution_profile_sha256=self._digest(coarse_profile),
            provider_task_id="coarse-task", simulated=True,
        )
        crop = build_stage_receipt(
            receipt_id="run1_crop", run_id="run1", stage="crop", attempt=1,
            status="succeeded", parent_receipt_sha256=stage_receipt_sha256(coarse),
            input_artifacts=[coarse_video], output_artifacts=[crop_video], simulated=True,
        )
        supplement = build_stage_receipt(
            receipt_id="run1_supplement", run_id="run1", stage="supplement", attempt=1,
            status="succeeded", parent_receipt_sha256=stage_receipt_sha256(crop),
            input_artifacts=[crop_video], output_artifacts=[processed_video], simulated=True,
        )
        evidence = build_quality_evidence(
            processed_video, pipeline["stages"][3], evaluator_id="simulated-quality",
            evaluator_version="video-quality/v1", simulated=True,
        )
        quality = build_stage_receipt(
            receipt_id="run1_quality_assessment", run_id="run1", stage="quality_assessment",
            attempt=1, status="succeeded", parent_receipt_sha256=stage_receipt_sha256(supplement),
            input_artifacts=[processed_video], output_artifacts=[],
            quality_evidence_sha256_value=quality_evidence_sha256(evidence), simulated=True,
        )
        fine = build_stage_receipt(
            receipt_id="run1_fine_generation", run_id="run1", stage="fine_generation",
            attempt=1, status="succeeded", parent_receipt_sha256=stage_receipt_sha256(quality),
            input_artifacts=[processed_video], output_artifacts=[fine_video],
            execution_profile_sha256=self._digest(fine_profile), provider_task_id="fine-task",
            simulated=True,
        )
        return pipeline, build_video_run(
            run_id="run1", pipeline=pipeline, state="succeeded",
            execution_profiles=[coarse_profile, fine_profile],
            receipts=[coarse, crop, supplement, quality, fine],
            quality_evidence=evidence, latest_artifact=fine_video,
        )

    @staticmethod
    def _digest(value: dict) -> str:
        return canonical_json_sha256(value)

    @staticmethod
    def _rehash_parent_chain(run: dict) -> None:
        for index, receipt in enumerate(run["receipts"]):
            receipt["parent_receipt_sha256"] = (
                None if index == 0 else stage_receipt_sha256(run["receipts"][index - 1])
            )

    def test_descriptor_rejects_non_hex_and_digest_mismatch(self):
        descriptor = artifact("a", "video/mp4")
        self.assertEqual(validate_artifact_descriptor(descriptor), descriptor)
        invalid = dict(descriptor, artifact_ref="artifact://sha256/" + "/" * 64)
        with self.assertRaises(ValueError):
            validate_artifact_descriptor(invalid)
        invalid = dict(descriptor, sha256="b" * 64)
        with self.assertRaises(ValueError):
            validate_artifact_descriptor(invalid)

    def test_profiles_and_run_validate_against_contracts(self):
        pipeline, run = self._successful_run()
        self.assertEqual(run["state"], "succeeded")
        self.assertEqual(run["receipts"][-1]["input_artifacts"], [
            run["quality_evidence"]["evaluated_artifact"],
        ])
        self.assertEqual(run["execution_profiles"][1]["input_artifacts"], {
            "source_video": run["quality_evidence"]["evaluated_artifact"],
        })
        validate_video_run(run, pipeline=pipeline)
        for name, value in (
            ("video-artifact-v1.json", run["latest_artifact"]),
            ("video-execution-profile-v1.json", run["execution_profiles"][0]),
            ("video-quality-evidence-v1.json", run["quality_evidence"]),
            ("video-stage-receipt-v1.json", run["receipts"][0]),
            ("video-run-v1.json", run),
        ):
            self.contract_validator(name).validate(value)

    def test_run_rejects_fine_without_quality_artifact_lineage(self):
        pipeline, run = self._successful_run()
        tampered = copy.deepcopy(run)
        tampered["receipts"][-1]["input_artifacts"] = [
            tampered["receipts"][1]["output_artifacts"][0],
        ]
        with self.assertRaises(ValueError):
            validate_video_run(tampered, pipeline=pipeline)

    def test_run_rejects_generation_receipt_input_not_matching_profile(self):
        pipeline, run = self._successful_run()
        tampered = copy.deepcopy(run)
        tampered["receipts"][0]["input_artifacts"] = [artifact("f", "image/png")]
        self._rehash_parent_chain(tampered)
        with self.assertRaises(ValueError):
            validate_video_run(tampered, pipeline=pipeline)

    def test_run_rejects_quality_evidence_not_matching_pipeline_assessment(self):
        pipeline, run = self._successful_run()
        changed_pipeline = copy.deepcopy(pipeline)
        changed_pipeline["stages"][3]["passed"] = False
        changed_pipeline["stages"][3]["metrics"] = {}
        changed_pipeline["stages"][3]["failures"] = [{
            "metric": "story_alignment", "reason": "missing_or_invalid", "threshold": 0.8,
        }]
        tampered = copy.deepcopy(run)
        tampered["pipeline_sha256"] = canonical_json_sha256(changed_pipeline)
        with self.assertRaises(ValueError):
            validate_video_run(tampered, pipeline=changed_pipeline)

    def test_run_rejects_non_simulated_receipts_or_evidence(self):
        pipeline, run = self._successful_run()
        non_simulated_receipt = copy.deepcopy(run)
        non_simulated_receipt["receipts"][0]["simulated"] = False
        self._rehash_parent_chain(non_simulated_receipt)
        with self.assertRaises(ValueError):
            validate_video_run(non_simulated_receipt, pipeline=pipeline)

        non_simulated_evidence = copy.deepcopy(run)
        non_simulated_evidence["quality_evidence"]["evaluator"]["simulated"] = False
        non_simulated_evidence["receipts"][3]["quality_evidence_sha256"] = quality_evidence_sha256(
            non_simulated_evidence["quality_evidence"]
        )
        self._rehash_parent_chain(non_simulated_evidence)
        with self.assertRaises(ValueError):
            validate_video_run(non_simulated_evidence, pipeline=pipeline)

    def test_simulator_records_complete_artifact_chain_and_gates_runtime_profile(self):
        with tempfile.TemporaryDirectory() as root:
            store = ArtifactStore(Path(root) / "artifacts")
            image_ref = store.put(b"source-image")
            pipeline = VideoPromptWorkflow("sim-project").build_pipeline(
                image_ref, ["scene:1"], {}, quality=QUALITY,
            )
            capability = TrustedCapabilitySimulator(
                Path(root) / "state.json", store, FakeProvider(), price_fen=10,
            )
            blocked = run_simulated_artifact_pipeline(pipeline, capability, run_id="blocked")
            self.assertEqual(blocked["state"], "blocked")
            self.assertFalse(blocked["submitted"])
            self.assertEqual(capability.state["tasks"], {})

            result = run_simulated_artifact_pipeline(
                pipeline, capability, run_id="run_simulated",
                runtime_capabilities=("video-execution-profile/v1",),
            )
            self.assertEqual(result["state"], "succeeded")
            run = result["run"]
            self.assertEqual([receipt["stage"] for receipt in run["receipts"]], [
                "coarse_generation", "crop", "supplement", "quality_assessment", "fine_generation",
            ])
            self.assertEqual(
                run["receipts"][-1]["input_artifacts"],
                [run["quality_evidence"]["evaluated_artifact"]],
            )
            self.assertTrue(run["quality_evidence"]["evaluator"]["simulated"])
            validate_video_run(run, pipeline=pipeline)

    def test_simulator_quality_rejection_stops_before_fine(self):
        with tempfile.TemporaryDirectory() as root:
            store = ArtifactStore(Path(root) / "artifacts")
            image_ref = store.put(b"source-image")
            pipeline = VideoPromptWorkflow("rejected-project").build_pipeline(
                image_ref, ["scene:1"], {}, quality={},
            )
            capability = TrustedCapabilitySimulator(
                Path(root) / "state.json", store, FakeProvider(), price_fen=10,
            )
            result = run_simulated_artifact_pipeline(
                pipeline, capability, run_id="run_rejected",
                runtime_capabilities=("video-execution-profile/v1",),
            )
            self.assertEqual(result["state"], "quality_rejected")
            self.assertEqual([receipt["stage"] for receipt in result["run"]["receipts"]], [
                "coarse_generation", "crop", "supplement", "quality_assessment",
            ])
            self.assertEqual(result["run"]["quality_evidence"]["overall_decision"], "rejected")

    def test_simulator_records_quality_evaluator_failure_as_terminal_receipt(self):
        with tempfile.TemporaryDirectory() as root:
            store = ArtifactStore(Path(root) / "artifacts")
            image_ref = store.put(b"source-image")
            pipeline = VideoPromptWorkflow("quality-error-project").build_pipeline(
                image_ref, ["scene:1"], {}, quality=QUALITY,
            )
            capability = TrustedCapabilitySimulator(
                Path(root) / "state.json", store, FakeProvider(), price_fen=10,
            )
            result = run_simulated_artifact_pipeline(
                pipeline, capability, run_id="run_quality_error",
                runtime_capabilities=("video-execution-profile/v1",), evaluator_id="",
            )
            self.assertEqual(result["state"], "failed")
            self.assertEqual(result["run"]["receipts"][-1]["stage"], "quality_assessment")
            self.assertEqual(result["run"]["receipts"][-1]["status"], "failed")
            self.assertIsNone(result["run"]["quality_evidence"])
            validate_video_run(result["run"], pipeline=pipeline)

    def test_simulator_records_terminal_run_when_fine_submit_exceeds_budget(self):
        with tempfile.TemporaryDirectory() as root:
            store = ArtifactStore(Path(root) / "artifacts")
            image_ref = store.put(b"source-image")
            pipeline = VideoPromptWorkflow("budget-project").build_pipeline(
                image_ref, ["scene:1"], {}, quality=QUALITY,
            )
            capability = TrustedCapabilitySimulator(
                Path(root) / "state.json", store, FakeProvider(),
                budget_fen=10, price_fen=10,
            )
            result = run_simulated_artifact_pipeline(
                pipeline, capability, run_id="run_budget",
                runtime_capabilities=("video-execution-profile/v1",),
            )
            self.assertEqual(result["state"], "failed")
            self.assertEqual(result["run"]["receipts"][-1]["stage"], "fine_generation")
            self.assertEqual(result["run"]["receipts"][-1]["status"], "failed")
            self.assertEqual(result["run"]["receipts"][-1]["error"], "fine_execution:RuntimeError")
            validate_video_run(result["run"], pipeline=pipeline)


if __name__ == "__main__":
    unittest.main()

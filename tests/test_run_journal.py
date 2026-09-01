"""Invariant tests for simulator-only durable video-run checkpoints.

These tests deliberately use no provider credentials.  They exercise the
local fake provider and content-addressed artifact store so that the journal
cannot be mistaken for evidence of a real video-generation integration.
"""

from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

from story_video_agent.artifact_lineage import (
    build_artifact_descriptor,
    stage_receipt_sha256,
    validate_video_run,
)
from story_video_agent.control_plan import canonical_json_sha256
from story_video_agent.execution import (
    ArtifactStore,
    FakeProvider,
    TrustedCapabilitySimulator,
    run_simulated_artifact_pipeline,
)
from story_video_agent.run_journal import (
    build_run_checkpoint,
    validate_run_checkpoint,
    validate_run_checkpoint_transition,
)
from story_video_agent.workflow import VideoPromptWorkflow


QUALITY = {
    "story_alignment": 0.9,
    "identity_consistency": 0.9,
    "motion_quality": 0.9,
    "continuity": 0.9,
    "artifact_free": 0.9,
}
PROFILE_CAPABILITY = "video-execution-profile/v1"


class RunJournalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = ArtifactStore(self.root / "artifacts")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def capability(self, state_name: str = "state.json") -> TrustedCapabilitySimulator:
        return TrustedCapabilitySimulator(
            self.root / state_name, self.store, FakeProvider(), price_fen=10,
        )

    def pipeline(self) -> dict:
        source_image = self.store.put(b"journal-source-image")
        return VideoPromptWorkflow("run-journal-project").build_pipeline(
            source_image,
            ["scene:run-journal"],
            {"motion": "follow"},
            quality=QUALITY,
        )

    def successful_run(self, pipeline: dict, capability: TrustedCapabilitySimulator, *, run_id: str) -> dict:
        result = run_simulated_artifact_pipeline(
            pipeline,
            capability,
            run_id=run_id,
            runtime_capabilities=(PROFILE_CAPABILITY,),
        )
        self.assertEqual(result["state"], "succeeded")
        return result["run"]

    @staticmethod
    def checkpoint(
        pipeline: dict, run: dict, *, state: str = "running", next_stage: str | None,
        current_request_id: str | None, profiles: list[dict], receipts: list[dict],
        quality_evidence: dict | None = None, latest_artifact: dict | None = None,
        cancel_requested: bool = False, submitted: bool = False, revision: int = 1,
    ) -> dict:
        return build_run_checkpoint(
            run_id=run["run_id"],
            pipeline_sha256=canonical_json_sha256(pipeline),
            state=state,
            next_stage=next_stage,
            current_request_id=current_request_id,
            execution_profiles=profiles,
            receipts=receipts,
            quality_evidence=quality_evidence,
            latest_artifact=latest_artifact,
            cancel_requested=cancel_requested,
            submitted=submitted,
            revision=revision,
        )

    def test_checkpoint_stage_advances_by_one_successful_receipt_only(self) -> None:
        pipeline = self.pipeline()
        run = self.successful_run(pipeline, self.capability(), run_id="journal_advance")
        coarse_profile = run["execution_profiles"][0]
        initial = self.checkpoint(
            pipeline, run,
            next_stage="coarse_generation",
            current_request_id=coarse_profile["request_id"],
            profiles=[coarse_profile],
            receipts=[],
        )
        after_coarse = self.checkpoint(
            pipeline, run,
            next_stage="crop",
            current_request_id=None,
            profiles=[coarse_profile],
            receipts=run["receipts"][:1],
            submitted=True,
            revision=2,
        )

        advanced = validate_run_checkpoint_transition(initial, after_coarse)
        self.assertEqual(advanced["next_stage"], "crop")
        self.assertEqual([receipt["stage"] for receipt in advanced["receipts"]], [
            "coarse_generation",
        ])

        skipped = self.checkpoint(
            pipeline, run,
            next_stage="supplement",
            current_request_id=None,
            profiles=[coarse_profile],
            receipts=run["receipts"][:2],
            submitted=True,
            revision=2,
        )
        with self.assertRaises(ValueError):
            validate_run_checkpoint_transition(initial, skipped)

    def test_checkpoint_cancel_and_submission_flags_cannot_roll_back(self) -> None:
        pipeline = self.pipeline()
        run = self.successful_run(pipeline, self.capability(), run_id="journal_flags")
        coarse_profile = run["execution_profiles"][0]
        submitted = self.checkpoint(
            pipeline, run,
            next_stage="coarse_generation",
            current_request_id=coarse_profile["request_id"],
            profiles=[coarse_profile],
            receipts=[],
            submitted=True,
        )

        submission_rollback = copy.deepcopy(submitted)
        submission_rollback["submitted"] = False
        submission_rollback["revision"] = 2
        with self.assertRaises(ValueError):
            validate_run_checkpoint_transition(submitted, submission_rollback)

        cancel_requested = copy.deepcopy(submitted)
        cancel_requested["cancel_requested"] = True
        cancel_requested["revision"] = 2
        cancel_requested = validate_run_checkpoint_transition(submitted, cancel_requested)
        self.assertTrue(cancel_requested["cancel_requested"])

        cancellation_rollback = copy.deepcopy(cancel_requested)
        cancellation_rollback["cancel_requested"] = False
        cancellation_rollback["revision"] = 3
        with self.assertRaises(ValueError):
            validate_run_checkpoint_transition(cancel_requested, cancellation_rollback)

    def test_checkpoint_rejects_profile_current_request_and_lineage_tampering(self) -> None:
        pipeline = self.pipeline()
        capability = self.capability()
        run = self.successful_run(pipeline, self.capability("source-state.json"), run_id="journal_tamper")
        coarse_profile = run["execution_profiles"][0]
        coarse_request = pipeline["stages"][0]["request"]
        capability.submit(coarse_request)

        initial = self.checkpoint(
            pipeline, run,
            next_stage="coarse_generation",
            current_request_id=coarse_profile["request_id"],
            profiles=[coarse_profile],
            receipts=[],
            submitted=True,
        )
        capability.save_run_checkpoint(initial)

        profile_tampered = copy.deepcopy(initial)
        profile_tampered["execution_profiles"][0]["request_sha256"] = "f" * 64
        profile_tampered["revision"] = 2
        with self.assertRaises(ValueError):
            capability.save_run_checkpoint(profile_tampered)

        current_tampered = copy.deepcopy(initial)
        current_tampered["current_request_id"] = "unrelated-request"
        current_tampered["revision"] = 2
        with self.assertRaises(ValueError):
            validate_run_checkpoint(current_tampered)

        after_crop = self.checkpoint(
            pipeline, run,
            next_stage="supplement",
            current_request_id=None,
            profiles=[coarse_profile],
            receipts=run["receipts"][:2],
            submitted=True,
            revision=3,
        )
        lineage_tampered = copy.deepcopy(after_crop)
        lineage_tampered["receipts"][1]["parent_receipt_sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            validate_run_checkpoint(lineage_tampered)

    def test_complete_video_run_requires_exact_checkpoint_and_pipeline_binding(self) -> None:
        pipeline = self.pipeline()
        source_capability = self.capability("source-state.json")
        original_run = self.successful_run(
            pipeline, source_capability, run_id="journal_complete",
        )
        alternate_run = copy.deepcopy(original_run)
        alternate_artifact = build_artifact_descriptor(
            self.store.put(b"alternate-final-video"), "video/mp4",
        )
        alternate_run["receipts"][-1]["output_artifacts"] = [alternate_artifact]
        alternate_run["latest_artifact"] = alternate_artifact
        validate_video_run(alternate_run, pipeline=pipeline)

        capability = self.capability("completion-state.json")
        coarse_request = pipeline["stages"][0]["request"]
        fine_request = pipeline["fine_request"]["request"]
        capability.submit(coarse_request)
        capability.submit(fine_request)
        for request in (coarse_request, fine_request):
            task = capability.poll(request["request_id"])
            while task["state"] not in capability.TERMINAL:
                task = capability.poll(request["request_id"])
        # This test deliberately models a terminal manifest with another
        # artifact.  Keep the local terminal task binding consistent with that
        # constructed receipt so completion validation can reject only the
        # intended manifest/pipeline mismatch below.
        capability.state["tasks"][fine_request["request_id"]]["artifact_ref"] = (
            alternate_artifact["artifact_ref"]
        )
        capability._save()
        terminal_checkpoint = self.checkpoint(
            pipeline, alternate_run,
            state="succeeded",
            next_stage=None,
            current_request_id=None,
            profiles=alternate_run["execution_profiles"],
            receipts=alternate_run["receipts"],
            quality_evidence=alternate_run["quality_evidence"],
            latest_artifact=alternate_artifact,
            submitted=True,
        )
        capability.save_run_checkpoint(terminal_checkpoint)

        with self.assertRaises(ValueError):
            capability.complete_video_run(original_run, pipeline=pipeline, submitted=True)

        changed_pipeline = copy.deepcopy(pipeline)
        changed_pipeline["project_id"] = "different-project"
        with self.assertRaises(ValueError):
            capability.complete_video_run(alternate_run, pipeline=changed_pipeline, submitted=True)

        stored = capability.complete_video_run(alternate_run, pipeline=pipeline, submitted=True)
        self.assertEqual(stored, alternate_run)
        self.assertIsNone(capability.get_run_checkpoint(alternate_run["run_id"]))
        self.assertEqual(capability.get_completed_video_run(alternate_run["run_id"]), alternate_run)
        self.assertEqual(
            capability.complete_video_run(alternate_run, pipeline=pipeline, submitted=True),
            alternate_run,
        )
        with self.assertRaises(ValueError):
            capability.complete_video_run(alternate_run, pipeline=pipeline, submitted=False)

    def test_terminal_checkpoint_rejects_live_profile_task_without_receipt_binding(self) -> None:
        pipeline = self.pipeline()
        source_run = self.successful_run(
            pipeline, self.capability("source-state.json"), run_id="journal_live_task",
        )
        capability = self.capability("live-task-state.json")
        capability.submit(pipeline["stages"][0]["request"])
        capability.submit(pipeline["fine_request"]["request"])
        receipts = copy.deepcopy(source_run["receipts"])
        for receipt in receipts:
            if receipt["stage"] in {"coarse_generation", "fine_generation"}:
                receipt["provider_task_id"] = None
        for index in range(1, len(receipts)):
            receipts[index]["parent_receipt_sha256"] = stage_receipt_sha256(receipts[index - 1])
        terminal_checkpoint = self.checkpoint(
            pipeline, source_run,
            state="succeeded",
            next_stage=None,
            current_request_id=None,
            profiles=source_run["execution_profiles"],
            receipts=receipts,
            quality_evidence=source_run["quality_evidence"],
            latest_artifact=source_run["latest_artifact"],
            submitted=True,
        )
        with self.assertRaisesRegex(ValueError, "non-terminal simulator task"):
            capability.save_run_checkpoint(terminal_checkpoint)


if __name__ == "__main__":
    unittest.main()

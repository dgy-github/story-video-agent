import base64
import tempfile
import unittest
from pathlib import Path

from story_video_agent import (
    ArtifactStore,
    FakeProvider,
    TrustedCapabilitySimulator,
    VideoPromptWorkflow,
    run_simulated_artifact_pipeline,
)
from story_video_agent.execution import cancel_simulated_artifact_pipeline


QUALITY = {
    "story_alignment": 0.9,
    "identity_consistency": 0.9,
    "motion_quality": 0.9,
    "continuity": 0.9,
    "artifact_free": 0.9,
}
SIMULATED_PROFILE_CAPABILITY = ("video-execution-profile/v1",)


class SimulatedProcessStop(BaseException):
    """Deliberately bypasses ordinary operation-error handling in tests."""


class CrashAfterSubmitSimulator(TrustedCapabilitySimulator):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.crash_once = True

    def submit(self, request, **kwargs):
        task = super().submit(request, **kwargs)
        if self.crash_once:
            self.crash_once = False
            raise SimulatedProcessStop("after durable provider submit")
        return task


class ExceptionAfterPersistedSubmitSimulator(TrustedCapabilitySimulator):
    """Raise an ordinary error after the local task reservation is durable."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.raise_once = True

    def submit(self, request, **kwargs):
        task = super().submit(request, **kwargs)
        if self.raise_once:
            self.raise_once = False
            raise RuntimeError("submit transport failed after durable task")
        return task


class ExceptionAfterDurablePollSimulator(TrustedCapabilitySimulator):
    """Raise after a normal poll has durably updated the local task state."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.raise_once = True

    def poll(self, request_id):
        task = super().poll(request_id)
        if self.raise_once:
            self.raise_once = False
            raise RuntimeError("poll transport failed after durable task state")
        return task


class ExceptionAfterFineSuccessPollSimulator(TrustedCapabilitySimulator):
    """Raise after the final provider task reaches a durable success state."""

    def __init__(self, *args, fine_request_id, **kwargs):
        super().__init__(*args, **kwargs)
        self.fine_request_id = fine_request_id
        self.raise_once = True

    def poll(self, request_id):
        task = super().poll(request_id)
        if (self.raise_once and request_id == self.fine_request_id
                and task["state"] == "succeeded"):
            self.raise_once = False
            raise RuntimeError("poll failed after durable fine success")
        return task


class PollTransportErrorProvider(FakeProvider):
    """Simulate a provider error before a poll response is available."""

    def poll(self, task_id):
        raise RuntimeError("poll transport failed before response")


class CancelTransportErrorProvider(FakeProvider):
    """Simulate a provider cancellation request failing at the boundary."""

    def cancel(self, task_id):
        raise KeyError("provider cancellation transport failed")


class CrashOnFinePollProvider(FakeProvider):
    def __init__(self, fine_request_id):
        super().__init__()
        self.fine_request_id = fine_request_id
        self.crash_once = True

    def poll(self, task_id):
        if task_id == self.fine_request_id and self.crash_once:
            self.crash_once = False
            raise SimulatedProcessStop("before fine poll result")
        return super().poll(task_id)


class RetryThenCrashProvider(FakeProvider):
    def __init__(self, coarse_request_id):
        super().__init__()
        self.coarse_request_id = coarse_request_id
        self.coarse_polls = 0

    def poll(self, task_id):
        if task_id == self.coarse_request_id:
            self.coarse_polls += 1
            if self.coarse_polls == 1:
                return {"state": "transient_error", "error": "rate_limited"}
            raise SimulatedProcessStop("after retry state was durable")
        return super().poll(task_id)


class ArtifactRunRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = ArtifactStore(self.root / "artifacts")
        self.image_ref = self.store.put(b"source-image")
        self.pipeline = VideoPromptWorkflow("recovery-project").build_pipeline(
            self.image_ref, ["scene:1"], {}, quality=QUALITY,
        )
        self.coarse_id = self.pipeline["stages"][0]["request"]["request_id"]
        self.fine_id = self.pipeline["fine_request"]["request"]["request_id"]

    def tearDown(self):
        self.temp.cleanup()

    def capability(self, provider=None, **kwargs):
        return TrustedCapabilitySimulator(
            self.root / "state.json", self.store, provider or FakeProvider(),
            price_fen=10, **kwargs,
        )

    def execute(self, capability, run_id="recoverable"):
        return run_simulated_artifact_pipeline(
            self.pipeline, capability, run_id=run_id,
            runtime_capabilities=SIMULATED_PROFILE_CAPABILITY,
        )

    def test_resume_after_coarse_submit_does_not_create_or_charge_another_task(self):
        crashing = CrashAfterSubmitSimulator(
            self.root / "state.json", self.store, FakeProvider(), price_fen=10,
        )
        with self.assertRaises(SimulatedProcessStop):
            self.execute(crashing)
        checkpoint = crashing.get_run_checkpoint("recoverable")
        self.assertEqual(checkpoint["next_stage"], "coarse_generation")
        self.assertFalse(checkpoint["submitted"])
        self.assertEqual(set(crashing.state["tasks"]), {self.coarse_id})

        recovered = self.capability()
        result = self.execute(recovered)
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(set(recovered.state["tasks"]), {self.coarse_id, self.fine_id})
        self.assertEqual(recovered.state["spent_fen"], 20)

    def test_submit_exception_after_durable_task_keeps_run_resumable(self):
        failing = ExceptionAfterPersistedSubmitSimulator(
            self.root / "state.json", self.store, FakeProvider(), price_fen=10,
        )
        with self.assertRaisesRegex(RuntimeError, "after durable task"):
            self.execute(failing)

        checkpoint = failing.get_run_checkpoint("recoverable")
        self.assertEqual(checkpoint["state"], "running")
        self.assertEqual(checkpoint["next_stage"], "coarse_generation")
        self.assertEqual(checkpoint["current_request_id"], self.coarse_id)
        self.assertTrue(checkpoint["submitted"])
        self.assertEqual(failing.state["tasks"][self.coarse_id]["state"], "queued")
        self.assertEqual(failing.state["reserved_fen"], 10)
        self.assertIsNone(failing.get_completed_video_run("recoverable"))

        recovered = self.capability()
        result = self.execute(recovered)
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(set(recovered.state["tasks"]), {self.coarse_id, self.fine_id})
        self.assertEqual(recovered.state["reserved_fen"], 0)
        self.assertEqual(recovered.state["spent_fen"], 20)

    def test_poll_exception_keeps_running_task_and_budget_resumable(self):
        failing = ExceptionAfterDurablePollSimulator(
            self.root / "state.json", self.store, FakeProvider(), price_fen=10,
        )
        with self.assertRaisesRegex(RuntimeError, "after durable task state"):
            self.execute(failing)

        checkpoint = failing.get_run_checkpoint("recoverable")
        self.assertEqual(checkpoint["state"], "running")
        self.assertEqual(checkpoint["next_stage"], "coarse_generation")
        self.assertEqual(checkpoint["current_request_id"], self.coarse_id)
        self.assertTrue(checkpoint["submitted"])
        self.assertEqual(failing.state["tasks"][self.coarse_id]["state"], "running")
        self.assertEqual(failing.state["reserved_fen"], 10)
        self.assertIsNone(failing.get_completed_video_run("recoverable"))

        recovered = self.capability()
        result = self.execute(recovered)
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(set(recovered.state["tasks"]), {self.coarse_id, self.fine_id})
        self.assertEqual(recovered.state["reserved_fen"], 0)
        self.assertEqual(recovered.state["spent_fen"], 20)

    def test_provider_poll_exception_does_not_reset_timeout_after_restart(self):
        failing = self.capability(PollTransportErrorProvider(), timeout_polls=1)
        failing.submit(self.pipeline["stages"][0]["request"])
        with self.assertRaisesRegex(RuntimeError, "before response"):
            failing.poll(self.coarse_id)

        self.assertEqual(failing.state["tasks"][self.coarse_id]["poll_count"], 1)
        self.assertEqual(failing.state["tasks"][self.coarse_id]["state"], "queued")
        self.assertEqual(failing.state["reserved_fen"], 10)

        recovered = self.capability(FakeProvider(), timeout_polls=1)
        timed_out = recovered.poll(self.coarse_id)
        self.assertEqual(timed_out["state"], "failed")
        self.assertEqual(timed_out["error"], "timeout")
        self.assertEqual(timed_out["poll_count"], 2)
        self.assertEqual(recovered.state["reserved_fen"], 0)
        self.assertEqual(recovered.state["spent_fen"], 0)

    def test_cancel_after_terminal_success_records_success_then_cancels_next_stage(self):
        provider = FakeProvider({
            self.coarse_id: [{
                "state": "succeeded",
                "content": base64.b64encode(b"coarse-video").decode(),
            }],
        })
        crashed = ExceptionAfterDurablePollSimulator(
            self.root / "state.json", self.store, provider, price_fen=10,
        )
        with self.assertRaisesRegex(RuntimeError, "after durable task state"):
            self.execute(crashed)
        self.assertEqual(crashed.state["tasks"][self.coarse_id]["state"], "succeeded")

        recovered_provider = FakeProvider()
        recovered = self.capability(recovered_provider)
        result = cancel_simulated_artifact_pipeline(
            self.pipeline, recovered, run_id="recoverable",
            runtime_capabilities=SIMULATED_PROFILE_CAPABILITY,
        )
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(
            [(receipt["stage"], receipt["status"]) for receipt in result["run"]["receipts"]],
            [("coarse_generation", "succeeded"), ("crop", "cancelled")],
        )
        self.assertEqual(recovered_provider.cancelled, set())
        self.assertEqual(recovered.state["spent_fen"], 10)
        self.assertEqual(recovered.state["reserved_fen"], 0)

    def test_cancel_after_terminal_fine_success_preserves_successful_run(self):
        crashed = ExceptionAfterFineSuccessPollSimulator(
            self.root / "state.json", self.store, FakeProvider(), price_fen=10,
            fine_request_id=self.fine_id,
        )
        with self.assertRaisesRegex(RuntimeError, "durable fine success"):
            self.execute(crashed)
        self.assertEqual(crashed.state["tasks"][self.fine_id]["state"], "succeeded")

        result = cancel_simulated_artifact_pipeline(
            self.pipeline, self.capability(), run_id="recoverable",
            runtime_capabilities=SIMULATED_PROFILE_CAPABILITY,
        )
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(result["run"]["receipts"][-1]["stage"], "fine_generation")
        self.assertEqual(result["run"]["receipts"][-1]["status"], "succeeded")

    def test_cancel_after_terminal_failure_preserves_failure_outcome(self):
        provider = FakeProvider({
            self.coarse_id: [{"state": "failed", "error": "provider_down"}],
        })
        crashed = ExceptionAfterDurablePollSimulator(
            self.root / "state.json", self.store, provider,
            price_fen=10, max_retries=0,
        )
        with self.assertRaisesRegex(RuntimeError, "after durable task state"):
            self.execute(crashed)
        recovered = self.capability(FakeProvider(), max_retries=0)
        result = cancel_simulated_artifact_pipeline(
            self.pipeline, recovered, run_id="recoverable",
            runtime_capabilities=SIMULATED_PROFILE_CAPABILITY,
        )
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["run"]["receipts"][-1]["status"], "failed")
        self.assertEqual(result["run"]["receipts"][-1]["error"], "provider_down")
        self.assertEqual(recovered.state["reserved_fen"], 0)

    def test_cancel_provider_error_keeps_durable_intent_and_task(self):
        crashing = CrashAfterSubmitSimulator(
            self.root / "state.json", self.store, FakeProvider(), price_fen=10,
        )
        with self.assertRaises(SimulatedProcessStop):
            self.execute(crashing)

        failing_cancel = self.capability(CancelTransportErrorProvider())
        with self.assertRaises(KeyError):
            cancel_simulated_artifact_pipeline(
                self.pipeline, failing_cancel, run_id="recoverable",
                runtime_capabilities=SIMULATED_PROFILE_CAPABILITY,
            )
        checkpoint = failing_cancel.get_run_checkpoint("recoverable")
        self.assertTrue(checkpoint["cancel_requested"])
        self.assertEqual(checkpoint["state"], "running")
        self.assertEqual(failing_cancel.state["tasks"][self.coarse_id]["state"], "queued")
        self.assertEqual(failing_cancel.state["reserved_fen"], 10)
        self.assertIsNone(failing_cancel.get_completed_video_run("recoverable"))

        recovered = self.capability(FakeProvider())
        result = cancel_simulated_artifact_pipeline(
            self.pipeline, recovered, run_id="recoverable",
            runtime_capabilities=SIMULATED_PROFILE_CAPABILITY,
        )
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(recovered.state["reserved_fen"], 0)

    def test_cancel_completed_run_is_idempotent_and_rejects_other_pipeline(self):
        capability = self.capability()
        first = self.execute(capability, run_id="terminal_cancel")
        repeated = cancel_simulated_artifact_pipeline(
            self.pipeline, self.capability(), run_id="terminal_cancel",
        )
        self.assertEqual(repeated["state"], "succeeded")
        self.assertEqual(repeated["run"], first["run"])

        changed_pipeline = dict(self.pipeline)
        changed_pipeline["project_id"] = "different-project"
        with self.assertRaisesRegex(ValueError, "different pipeline"):
            cancel_simulated_artifact_pipeline(
                changed_pipeline, self.capability(), run_id="terminal_cancel",
            )

    def test_completed_run_replays_without_current_runtime_capability(self):
        first = self.execute(self.capability(), run_id="terminal_replay")

        # The terminal manifest is self-validating and hash-bound to the
        # supplied pipeline.  Its historical source need not be re-read while
        # serving an idempotent replay.
        (self.store.root / self.image_ref.rsplit("/", 1)[-1]).unlink()
        replayed = run_simulated_artifact_pipeline(
            self.pipeline, self.capability(), run_id="terminal_replay",
        )

        self.assertEqual(replayed["state"], "succeeded")
        self.assertEqual(replayed["run"], first["run"])
        self.assertTrue(replayed["submitted"])

    def test_terminal_replay_rejects_a_different_pipeline_without_capability(self):
        self.execute(self.capability(), run_id="terminal_pipeline_binding")
        changed_pipeline = dict(self.pipeline)
        changed_pipeline["project_id"] = "different-project"

        with self.assertRaisesRegex(ValueError, "different pipeline"):
            run_simulated_artifact_pipeline(
                changed_pipeline, self.capability(),
                run_id="terminal_pipeline_binding",
            )

    def test_active_run_stays_blocked_without_execution_profile_capability(self):
        crashing = CrashAfterSubmitSimulator(
            self.root / "state.json", self.store, FakeProvider(), price_fen=10,
        )
        with self.assertRaises(SimulatedProcessStop):
            self.execute(crashing, run_id="active_without_capability")
        checkpoint = crashing.get_run_checkpoint("active_without_capability")

        recovered = self.capability()
        blocked = run_simulated_artifact_pipeline(
            self.pipeline, recovered, run_id="active_without_capability",
        )

        self.assertEqual(blocked["state"], "blocked")
        self.assertEqual(
            blocked["reason"], "runtime_does_not_support_execution_profiles",
        )
        self.assertEqual(
            blocked["required_capability"], "video-execution-profile/v1",
        )
        self.assertEqual(
            recovered.get_run_checkpoint("active_without_capability"), checkpoint,
        )
        self.assertEqual(set(recovered.state["tasks"]), {self.coarse_id})

    def test_completed_controlled_run_replays_without_current_capabilities(self):
        from story_video_agent.rust_bridge import CONTROL_PLAN_CAPABILITY
        from story_video_agent.scene_constraints import build_scene_control_bundle

        scene = build_scene_control_bundle(
            camera=[{"x": 0, "y": 0}], actor=[{"x": 0, "y": 0}],
            ownership_events=[], interaction_events=[], occlusion_track=[],
            previous_shot={}, current_shot={}, dialogue_events=[], face_events=[],
        )
        controlled_pipeline = VideoPromptWorkflow("controlled-recovery").build_pipeline_v2(
            self.image_ref, ["scene:1"], {}, scene_control_bundle=scene,
            quality=QUALITY,
        )
        first = run_simulated_artifact_pipeline(
            controlled_pipeline, self.capability(), run_id="terminal_controlled",
            runtime_capabilities=(
                *SIMULATED_PROFILE_CAPABILITY, CONTROL_PLAN_CAPABILITY,
            ),
        )
        replayed = run_simulated_artifact_pipeline(
            controlled_pipeline, self.capability(), run_id="terminal_controlled",
        )

        self.assertEqual(replayed["run"], first["run"])
        self.assertEqual(replayed["control_enforcement"], "simulated_contract_only")

    def test_active_runs_cannot_share_a_generation_request(self):
        crashing = CrashAfterSubmitSimulator(
            self.root / "state.json", self.store, FakeProvider(), price_fen=10,
        )
        with self.assertRaises(SimulatedProcessStop):
            self.execute(crashing, run_id="owner_a")

        second = self.capability()
        with self.assertRaisesRegex(ValueError, "already owned by active simulated run"):
            self.execute(second, run_id="owner_b")
        self.assertEqual(set(second.state["runs"]), {"owner_a"})
        self.assertEqual(set(second.state["tasks"]), {self.coarse_id})
        self.assertEqual(second.state["reserved_fen"], 10)

    def test_completed_run_history_does_not_block_a_new_run(self):
        first = self.execute(self.capability(), run_id="completed_owner")
        second = self.execute(self.capability(), run_id="new_owner")
        self.assertEqual(first["state"], "succeeded")
        self.assertEqual(second["state"], "succeeded")
        self.assertEqual(self.capability().state["spent_fen"], 20)

    def test_resume_after_crop_artifact_write_reuses_the_content_addressed_output(self):
        original_put = self.store.put
        crashed = False

        def put_then_stop_after_crop(content):
            nonlocal crashed
            artifact_ref = original_put(content)
            if not crashed and b"|crop:" in content:
                crashed = True
                raise SimulatedProcessStop("after crop artifact write")
            return artifact_ref

        self.store.put = put_then_stop_after_crop
        capability = self.capability()
        with self.assertRaises(SimulatedProcessStop):
            self.execute(capability)
        checkpoint = capability.get_run_checkpoint("recoverable")
        self.assertEqual(checkpoint["next_stage"], "crop")
        self.assertEqual([item["stage"] for item in checkpoint["receipts"]], [
            "coarse_generation",
        ])
        artifact_count_after_stop = len(list((self.root / "artifacts").iterdir()))
        self.assertGreaterEqual(artifact_count_after_stop, 3)

        self.store.put = original_put
        recovered = self.capability()
        result = self.execute(recovered)
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(result["run"]["receipts"][1]["stage"], "crop")

    def test_resume_before_fine_poll_reuses_the_durable_fine_request(self):
        crashing = self.capability(CrashOnFinePollProvider(self.fine_id))
        with self.assertRaises(SimulatedProcessStop):
            self.execute(crashing)
        checkpoint = crashing.get_run_checkpoint("recoverable")
        self.assertEqual(checkpoint["next_stage"], "fine_generation")
        self.assertEqual(checkpoint["current_request_id"], self.fine_id)
        self.assertEqual(set(crashing.state["tasks"]), {self.coarse_id, self.fine_id})

        recovered = self.capability()
        result = self.execute(recovered)
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(set(recovered.state["tasks"]), {self.coarse_id, self.fine_id})
        self.assertEqual(recovered.state["spent_fen"], 20)

    def test_restart_preserves_retry_state_and_terminal_repeat_does_not_charge_again(self):
        crashing = self.capability(RetryThenCrashProvider(self.coarse_id))
        with self.assertRaises(SimulatedProcessStop):
            self.execute(crashing)
        recovered = self.capability()
        self.assertEqual(recovered.state["tasks"][self.coarse_id]["retry_count"], 1)

        first = self.execute(recovered)
        spent = recovered.state["spent_fen"]
        second = self.execute(self.capability())
        self.assertEqual(first["state"], "succeeded")
        self.assertEqual(second["state"], "succeeded")
        self.assertEqual(second["run"], first["run"])
        self.assertEqual(self.capability().state["spent_fen"], spent)
        self.assertEqual(set(self.capability().state["tasks"]), {
            self.coarse_id, self.fine_id,
        })

    def test_restart_can_cancel_only_the_checkpoint_owned_request(self):
        crashing = CrashAfterSubmitSimulator(
            self.root / "state.json", self.store, FakeProvider(), price_fen=10,
        )
        with self.assertRaises(SimulatedProcessStop):
            self.execute(crashing)

        provider = FakeProvider()
        recovered = self.capability(provider)
        result = cancel_simulated_artifact_pipeline(
            self.pipeline, recovered, run_id="recoverable",
            runtime_capabilities=SIMULATED_PROFILE_CAPABILITY,
        )
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(result["run"]["receipts"][-1]["stage"], "coarse_generation")
        self.assertEqual(result["run"]["receipts"][-1]["status"], "cancelled")
        self.assertEqual(provider.cancelled, {self.coarse_id})
        self.assertEqual(recovered.state["reserved_fen"], 0)
        self.assertEqual(recovered.state["spent_fen"], 0)

        repeated = self.execute(self.capability())
        self.assertEqual(repeated["state"], "cancelled")
        self.assertEqual(repeated["run"], result["run"])


if __name__ == "__main__":
    unittest.main()

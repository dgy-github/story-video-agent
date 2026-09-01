import base64
import tempfile
import unittest
from pathlib import Path

from story_video_agent.execution import (
    ArtifactStore, FakeProvider, SimulatedMediaProcessor,
    TrustedCapabilitySimulator, run_simulated_pipeline,
)
from story_video_agent.workflow import VideoPromptWorkflow


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = ArtifactStore(self.root / "artifacts")

    def tearDown(self):
        self.temp.cleanup()

    def capability(self, provider=None, **kwargs):
        return TrustedCapabilitySimulator(self.root / "state.json", self.store,
                                          provider or FakeProvider(), **kwargs)

    def test_artifacts_are_content_addressed_and_integrity_checked(self):
        ref = self.store.put(b"video")
        self.assertEqual(self.store.get(ref), b"video")
        self.assertEqual(self.store.put(b"video"), ref)
        (self.root / "artifacts" / ref.rsplit("/", 1)[1]).write_bytes(b"tampered")
        with self.assertRaises(RuntimeError): self.store.get(ref)

    def test_submit_is_idempotent_and_budget_is_reserved_then_charged(self):
        cap = self.capability(price_fen=80, budget_fen=100)
        request = {"request_id": "r1"}
        cap.submit(request)
        self.assertEqual(cap.submit(request)["request_id"], "r1")
        with self.assertRaises(RuntimeError): cap.submit({"request_id": "r2"})
        self.assertEqual(cap.poll("r1")["state"], "running")
        task = cap.poll("r1")
        self.assertEqual(task["state"], "succeeded")
        self.assertEqual(cap.state["spent_fen"], 80)
        self.assertEqual(cap.state["reserved_fen"], 0)

    def test_transient_failure_retries_then_succeeds(self):
        provider = FakeProvider({"r1": [
            {"state": "transient_error", "error": "rate_limited"},
            {"state": "succeeded", "content": base64.b64encode(b"ok").decode()},
        ]})
        cap = self.capability(provider, max_retries=2)
        cap.submit({"request_id": "r1"})
        self.assertEqual(cap.poll("r1")["retry_count"], 1)
        task = cap.poll("r1")
        self.assertEqual(task["state"], "succeeded")
        self.assertIn("retry:1", task["events"])

    def test_retry_exhaustion_releases_budget(self):
        provider = FakeProvider({"r1": [{"state": "failed", "error": "down"}]})
        cap = self.capability(provider, max_retries=1)
        cap.submit({"request_id": "r1"})
        cap.poll("r1")
        task = cap.poll("r1")
        self.assertEqual(task["state"], "failed")
        self.assertEqual(cap.state["spent_fen"], 0)
        self.assertEqual(cap.state["reserved_fen"], 0)

    def test_cancel_and_timeout_are_terminal_and_idempotent(self):
        cap = self.capability(FakeProvider({"r1": [{"state": "running"}]}), timeout_polls=1)
        cap.submit({"request_id": "r1"})
        cap.poll("r1")
        self.assertEqual(cap.poll("r1")["state"], "timed_out")
        self.assertEqual(cap.poll("r1")["state"], "timed_out")
        cap.submit({"request_id": "r2"})
        self.assertEqual(cap.cancel("r2")["state"], "cancelled")
        self.assertEqual(cap.cancel("r2")["state"], "cancelled")

    def test_state_recovers_after_restart(self):
        cap = self.capability(FakeProvider({"r1": [{"state": "running"}]}))
        cap.submit({"request_id": "r1"})
        cap.poll("r1")
        recovered = self.capability(FakeProvider({"r1": [
            {"state": "succeeded", "content": base64.b64encode(b"recovered").decode()}
        ]}))
        self.assertEqual(recovered.poll("r1")["state"], "succeeded")
        self.assertEqual(self.store.get(recovered.state["tasks"]["r1"]["artifact_ref"]), b"recovered")

    def test_invalid_download_fails_closed(self):
        provider = FakeProvider({"r1": [{"state": "succeeded", "content": "%%%"}]})
        cap = self.capability(provider, max_retries=0)
        cap.submit({"request_id": "r1"})
        self.assertEqual(cap.poll("r1")["state"], "failed")

    def test_media_operations_are_ordered_and_deterministic(self):
        cropped = SimulatedMediaProcessor.crop(b"video", 1, 4)
        supplemented = SimulatedMediaProcessor.supplement(cropped, [
            {"segment_id": "s1", "duration_seconds": 2}
        ])
        self.assertEqual(SimulatedMediaProcessor.concatenate([supplemented]),
                         b"video|crop:1-4|supplement:s1:2")

    def test_end_to_end_success_and_quality_rejection(self):
        metrics = {name: .9 for name in ("story_alignment", "identity_consistency",
                                         "motion_quality", "continuity", "artifact_free")}
        workflow = VideoPromptWorkflow("p1")
        pipeline = workflow.build_pipeline("artifact://sha256/" + "a" * 64, ["scene:1"], {},
                                           missing_segments=[{"purpose": "bridge", "duration_seconds": 1}],
                                           quality=metrics)
        result = run_simulated_pipeline(pipeline, self.capability(price_fen=50))
        self.assertEqual(result["state"], "succeeded")
        self.assertTrue(result["edited_artifact_ref"].startswith("artifact://sha256/"))
        rejected = VideoPromptWorkflow("p2").build_pipeline(
            "artifact://sha256/" + "b" * 64, ["scene:2"], {}, quality={})
        result = run_simulated_pipeline(rejected, self.capability(price_fen=50))
        self.assertEqual(result["state"], "quality_rejected")
        self.assertNotIn("fine", result)


if __name__ == "__main__": unittest.main()

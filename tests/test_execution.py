import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from story_video_agent.execution import (
    ArtifactStore, FakeProvider, SimulatedMediaProcessor,
    TrustedCapabilitySimulator, run_simulated_pipeline,
)
from story_video_agent.rust_bridge import CONTROL_PLAN_CAPABILITY, normalize_gateway_task_status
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

    def test_submit_records_canonical_fingerprint_and_rejects_request_id_collision(self):
        cap = self.capability(price_fen=80, budget_fen=200)
        request = {"request_id": "r1", "controls": {"camera": "push", "duration": 5}}
        task = cap.submit(request)
        canonical = json.dumps(request, ensure_ascii=False, sort_keys=True,
                               separators=(",", ":"), allow_nan=False).encode("utf-8")
        self.assertEqual(task["request_fingerprint"], hashlib.sha256(canonical).hexdigest())
        same_request_different_order = {
            "controls": {"duration": 5, "camera": "push"}, "request_id": "r1",
        }
        self.assertEqual(cap.submit(same_request_different_order), task)
        with self.assertRaises(ValueError):
            cap.submit({"request_id": "r1", "controls": {"camera": "orbit", "duration": 5}})
        self.assertEqual(cap.state["reserved_fen"], 80)
        self.assertEqual(set(cap.state["tasks"]), {"r1"})
        persisted = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(persisted["tasks"]["r1"]["request_fingerprint"], task["request_fingerprint"])
        recovered = self.capability()
        self.assertEqual(recovered.submit(same_request_different_order), task)
        with self.assertRaises(ValueError):
            recovered.submit({"request_id": "r1", "controls": {"camera": "orbit", "duration": 5}})

    def test_idempotency_key_reuses_semantic_request_across_request_ids(self):
        cap = self.capability(price_fen=80, budget_fen=200)
        first = cap.submit(
            {"request_id": "r1", "controls": {"camera": "push", "duration": 5}},
            idempotency_key="client-retry-1",
        )
        repeated = cap.submit(
            {"controls": {"duration": 5, "camera": "push"}, "request_id": "r2"},
            idempotency_key="client-retry-1",
        )
        self.assertEqual(repeated, first)
        self.assertEqual(set(cap.state["tasks"]), {"r1"})
        self.assertEqual(cap.state["reserved_fen"], 80)
        self.assertNotIn("client-retry-1", json.dumps(cap.state))
        recovered = self.capability()
        self.assertEqual(recovered.submit(
            {"request_id": "r3", "controls": {"camera": "push", "duration": 5}},
            idempotency_key="client-retry-1",
        ), first)
        with self.assertRaises(ValueError):
            recovered.submit(
                {"request_id": "r4", "controls": {"camera": "orbit", "duration": 5}},
                idempotency_key="client-retry-1",
            )
        self.assertEqual(set(recovered.state["tasks"]), {"r1"})
        self.assertEqual(recovered.state["reserved_fen"], 80)

    def test_legacy_task_without_fingerprint_cannot_be_resubmitted(self):
        state_path = self.root / "state.json"
        state_path.write_text(json.dumps({
            "tasks": {"r1": {"request_id": "r1", "state": "queued"}},
            "reserved_fen": 0,
            "spent_fen": 0,
        }), encoding="utf-8")
        cap = self.capability()
        with self.assertRaises(ValueError):
            cap.submit({"request_id": "r1"})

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
        provider = FakeProvider({"r1": [{"state": "running"}]})
        cap = self.capability(provider, timeout_polls=1)
        cap.submit({"request_id": "r1"})
        cap.poll("r1")
        timed_out = cap.poll("r1")
        self.assertEqual(timed_out["state"], "failed")
        self.assertEqual(timed_out["error"], "timeout")
        self.assertIn("error:timeout", timed_out["events"])
        self.assertEqual(cap.state["reserved_fen"], 0)
        self.assertEqual(cap.state["spent_fen"], 0)
        self.assertEqual(cap.poll("r1"), timed_out)
        self.assertEqual(provider.polls["r1"], 1)
        gateway_payload = {
            "schema": "media-gateway-task-status/v1",
            "status": timed_out["state"],
            "error": timed_out["error"],
        }
        self.assertEqual(normalize_gateway_task_status(gateway_payload), gateway_payload)
        recovered_provider = FakeProvider({"r1": [{"state": "succeeded", "content": base64.b64encode(b"late").decode()}]})
        recovered = self.capability(recovered_provider, timeout_polls=1)
        self.assertEqual(recovered.poll("r1"), timed_out)
        self.assertEqual(recovered_provider.polls, {})
        cap.submit({"request_id": "r2"})
        self.assertEqual(cap.cancel("r2")["state"], "cancelled")
        self.assertEqual(cap.cancel("r2")["state"], "cancelled")

    def test_legacy_timeout_state_recovers_as_failed_without_repolling(self):
        state_path = self.root / "state.json"
        state_path.write_text(json.dumps({
            "tasks": {"r1": {
                "request_id": "r1", "state": "timed_out", "poll_count": 2,
                "retry_count": 0, "reserved_fen": 100, "artifact_ref": None,
                "events": ["submitted", "running", "timed_out"],
            }},
            "reserved_fen": 100,
            "spent_fen": 0,
        }), encoding="utf-8")
        provider = FakeProvider({"r1": [{"state": "succeeded", "content": base64.b64encode(b"late").decode()}]})
        recovered = self.capability(provider)
        task = recovered.poll("r1")
        self.assertEqual(task["state"], "failed")
        self.assertEqual(task["error"], "timeout")
        self.assertIn("error:timeout", task["events"])
        self.assertNotIn("timed_out", task["events"])
        self.assertEqual(recovered.state["reserved_fen"], 0)
        self.assertEqual(task["reserved_fen"], 0)
        self.assertEqual(provider.polls, {})
        persisted = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["tasks"]["r1"]["state"], "failed")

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

    def test_controlled_pipeline_blocks_before_submit_without_runtime_capability(self):
        from story_video_agent.scene_constraints import build_scene_control_bundle

        scene = build_scene_control_bundle(
            camera=[{"x": 0, "y": 0}], actor=[{"x": 0, "y": 0}], ownership_events=[],
            interaction_events=[], occlusion_track=[], previous_shot={}, current_shot={},
            dialogue_events=[], face_events=[],
        )
        metrics = {name: .9 for name in (
            "story_alignment", "identity_consistency", "motion_quality", "continuity", "artifact_free",
        )}
        pipeline = VideoPromptWorkflow("p3").build_pipeline_v2(
            "artifact://sha256/" + "c" * 64, ["scene:3"], {},
            scene_control_bundle=scene, quality=metrics,
        )
        provider = FakeProvider()
        result = run_simulated_pipeline(pipeline, self.capability(provider))
        self.assertEqual(result["state"], "blocked")
        self.assertFalse(result["submitted"])
        self.assertEqual(provider.polls, {})
        self.assertEqual(self.capability().state["tasks"], {})

        legacy = VideoPromptWorkflow("p3_legacy").build_pipeline(
            "artifact://sha256/" + "e" * 64, ["scene:3"], {}, quality=metrics,
        )
        legacy["stages"][0]["request"]["scene_control_bundle"] = scene
        with self.assertRaises(ValueError):
            run_simulated_pipeline(
                legacy, self.capability(), runtime_capabilities=(CONTROL_PLAN_CAPABILITY,),
            )

    def test_controlled_pipeline_runs_only_with_explicit_simulated_capability(self):
        from story_video_agent.scene_constraints import build_scene_control_bundle

        scene = build_scene_control_bundle(
            camera=[{"x": 0, "y": 0}], actor=[{"x": 0, "y": 0}], ownership_events=[],
            interaction_events=[], occlusion_track=[], previous_shot={}, current_shot={},
            dialogue_events=[], face_events=[],
        )
        metrics = {name: .9 for name in (
            "story_alignment", "identity_consistency", "motion_quality", "continuity", "artifact_free",
        )}
        pipeline = VideoPromptWorkflow("p4").build_pipeline_v2(
            "artifact://sha256/" + "d" * 64, ["scene:4"], {},
            scene_control_bundle=scene, quality=metrics,
        )
        result = run_simulated_pipeline(
            pipeline, self.capability(price_fen=50),
            runtime_capabilities=(CONTROL_PLAN_CAPABILITY,),
        )
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(result["control_enforcement"], "simulated_contract_only")

        generator_pipeline = VideoPromptWorkflow("p4_generator").build_pipeline_v2(
            "artifact://sha256/" + "f" * 64, ["scene:4"], {},
            scene_control_bundle=scene, quality=metrics,
        )
        generator_result = run_simulated_pipeline(
            generator_pipeline, self.capability(price_fen=50),
            runtime_capabilities=(item for item in (CONTROL_PLAN_CAPABILITY,)),
        )
        self.assertEqual(generator_result["state"], "succeeded")


if __name__ == "__main__": unittest.main()

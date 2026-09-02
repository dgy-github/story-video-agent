import base64
import hashlib
import json
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

from story_video_agent.execution import (
    ArtifactStore, FakeProvider, SimulatedMediaProcessor,
    TrustedCapabilitySimulator, run_simulated_pipeline,
)
from story_video_agent.rust_bridge import CONTROL_PLAN_CAPABILITY, normalize_gateway_task_status
from story_video_agent.workflow import VideoPromptWorkflow


class CreateThenRaiseProvider(FakeProvider):
    """Fake provider with an ambiguous create outcome for recovery tests."""

    def __init__(self) -> None:
        super().__init__()
        self.create_calls: list[str] = []
        self.raise_once = True

    def create(self, task_id: str) -> None:
        self.create_calls.append(task_id)
        super().create(task_id)
        if self.raise_once:
            self.raise_once = False
            raise ConnectionError("response lost after provider accepted create")


class BlockingCreateProvider(FakeProvider):
    """Coordinates a submit/cancel race without making network calls."""

    def __init__(self) -> None:
        super().__init__()
        self.create_started = threading.Event()
        self.allow_create = threading.Event()
        self.cancel_called = threading.Event()
        self.events: list[str] = []

    def create(self, task_id: str) -> None:
        self.events.append("create")
        self.create_started.set()
        if not self.allow_create.wait(timeout=5):
            raise TimeoutError("test did not release create")
        super().create(task_id)

    def cancel(self, task_id: str) -> None:
        self.events.append("cancel")
        self.cancel_called.set()
        super().cancel(task_id)


class BlockingPollProvider(FakeProvider):
    """Coordinates a poll/cancel race with a deterministic success result."""

    def __init__(self) -> None:
        super().__init__()
        self.poll_started = threading.Event()
        self.allow_poll = threading.Event()
        self.cancel_called = threading.Event()
        self.events: list[str] = []

    def poll(self, task_id: str) -> dict:
        self.events.append("poll")
        self.poll_started.set()
        if not self.allow_poll.wait(timeout=5):
            raise TimeoutError("test did not release poll")
        return {"state": "succeeded", "content": base64.b64encode(b"race-video").decode()}

    def cancel(self, task_id: str) -> None:
        self.events.append("cancel")
        self.cancel_called.set()
        super().cancel(task_id)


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

    def test_artifact_publish_failure_does_not_leave_a_partial_digest_file(self):
        content = b"atomic-video"
        digest = hashlib.sha256(content).hexdigest()
        target = self.root / "artifacts" / digest
        with mock.patch("story_video_agent.execution.os.link", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.store.put(content)
        self.assertFalse(target.exists())
        self.assertEqual(list((self.root / "artifacts").glob("*.tmp")), [])
        self.assertEqual(self.store.get(self.store.put(content)), content)

    def test_artifact_store_concurrent_same_content_publication_is_idempotent(self):
        content = b"concurrent-video"
        digest = hashlib.sha256(content).hexdigest()
        target = self.root / "artifacts" / digest
        first_target_check = threading.Barrier(2)
        both_target_checks_complete = threading.Barrier(2)
        original_exists = Path.exists
        results: list[str] = []
        errors: list[Exception] = []

        def synchronize_initial_target_check(path: Path) -> bool:
            if path == target:
                first_target_check.wait(timeout=5)
                exists = original_exists(path)
                both_target_checks_complete.wait(timeout=5)
                return exists
            return original_exists(path)

        def publish() -> None:
            try:
                results.append(ArtifactStore(self.root / "artifacts").put(content))
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        with mock.patch.object(Path, "exists", synchronize_initial_target_check):
            workers = [threading.Thread(target=publish) for _ in range(2)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=5)

        self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.assertEqual(errors, [])
        self.assertEqual(results, [f"artifact://sha256/{digest}"] * 2)
        self.assertEqual(target.read_bytes(), content)
        self.assertEqual(list((self.root / "artifacts").glob("*.tmp")), [])

    def test_artifact_store_rejects_concurrent_digest_collision_without_clobbering_winner(self):
        digest = "a" * 64
        target = self.root / "artifacts" / digest

        class FixedDigest:
            def hexdigest(self) -> str:
                return digest

        def fixed_sha256(_: bytes) -> FixedDigest:
            return FixedDigest()

        def concurrent_winner(_: Path, __: Path) -> None:
            target.write_bytes(b"first-writer")
            raise FileExistsError()

        with mock.patch("story_video_agent.execution.hashlib.sha256", side_effect=fixed_sha256):
            with mock.patch("story_video_agent.execution.os.link", side_effect=concurrent_winner):
                with self.assertRaisesRegex(RuntimeError, "artifact digest collision"):
                    self.store.put(b"second-writer")

        self.assertEqual(target.read_bytes(), b"first-writer")
        self.assertEqual(list((self.root / "artifacts").glob("*.tmp")), [])

    def test_artifact_store_rejects_a_preexisting_corrupt_digest_file(self):
        content = b"expected-video"
        digest = hashlib.sha256(content).hexdigest()
        target = self.root / "artifacts" / digest
        target.write_bytes(b"partial")
        with self.assertRaisesRegex(RuntimeError, "artifact digest collision"):
            self.store.put(content)

    def test_state_publish_failure_keeps_previous_snapshot_and_cleans_temp(self):
        cap = self.capability()
        cap.submit({"request_id": "baseline"})
        before = (self.root / "state.json").read_bytes()
        with mock.patch("story_video_agent.execution.os.replace", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                cap.submit({"request_id": "r1"})
        self.assertEqual((self.root / "state.json").read_bytes(), before)
        self.assertEqual(list(self.root.glob(".state.json.*.tmp")), [])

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

    def test_submit_persists_intent_before_an_ambiguous_provider_create(self):
        provider = CreateThenRaiseProvider()
        request = {"request_id": "r1"}
        cap = self.capability(provider, price_fen=80, budget_fen=100)

        with self.assertRaisesRegex(ConnectionError, "response lost"):
            cap.submit(request)

        persisted = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        task = persisted["tasks"]["r1"]
        self.assertEqual(task["submission_state"], "pending")
        self.assertEqual(task["events"], ["submission_intent"])
        self.assertEqual(persisted["reserved_fen"], 80)
        self.assertEqual(provider.create_calls, ["r1"])

        recovered = self.capability(provider, price_fen=80, budget_fen=100)
        resumed = recovered.submit(request)
        self.assertEqual(resumed["submission_state"], "submitted")
        self.assertEqual(resumed["events"], ["submission_intent", "submitted"])
        self.assertEqual(provider.create_calls, ["r1", "r1"])
        self.assertEqual(recovered.state["reserved_fen"], 80)
        self.assertEqual(set(recovered.state["tasks"]), {"r1"})

    def test_cancelling_a_pending_submission_keeps_submit_idempotent(self):
        provider = CreateThenRaiseProvider()
        request = {"request_id": "r1"}
        cap = self.capability(provider, price_fen=80, budget_fen=100)

        with self.assertRaisesRegex(ConnectionError, "response lost"):
            cap.submit(request)
        cancelled = cap.cancel("r1")
        repeated = cap.submit(request)

        self.assertEqual(cancelled["state"], "cancelled")
        self.assertEqual(repeated, cancelled)
        self.assertEqual(provider.create_calls, ["r1"])
        self.assertEqual(cap.state["reserved_fen"], 0)

    def test_stale_state_writer_is_rejected_before_provider_create(self):
        first_provider = FakeProvider()
        stale_provider = FakeProvider()
        first = self.capability(first_provider)
        stale = self.capability(stale_provider)

        first.submit({"request_id": "first"})
        with self.assertRaisesRegex(RuntimeError, "simulator state changed"):
            stale.submit({"request_id": "stale"})

        persisted = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(set(persisted["tasks"]), {"first"})
        self.assertEqual(stale_provider.polls, {})
        self.assertEqual(set(stale.state["tasks"]), {"first"})

    def test_stale_state_writer_is_rejected_before_provider_cancel(self):
        first = self.capability(FakeProvider())
        first.submit({"request_id": "first"})
        stale_provider = FakeProvider()
        stale = self.capability(stale_provider)
        first.submit({"request_id": "newer"})

        with self.assertRaisesRegex(RuntimeError, "simulator state changed"):
            stale.cancel("first")

        self.assertEqual(stale_provider.cancelled, set())
        persisted = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        self.assertFalse(persisted["tasks"]["first"]["cancel_requested"])

    def test_simulator_creates_a_missing_state_parent_before_fencing(self):
        state_path = self.root / "missing" / "state.json"
        cap = TrustedCapabilitySimulator(state_path, self.store, FakeProvider())
        self.assertEqual(cap.submit({"request_id": "nested"})["state"], "queued")
        self.assertTrue(state_path.exists())

    def test_submit_and_cancel_are_serialized_across_simulator_instances(self):
        provider = BlockingCreateProvider()
        submitter = self.capability(provider)
        submit_error: list[Exception] = []

        def submit() -> None:
            try:
                submitter.submit({"request_id": "r1"})
            except Exception as exc:  # pragma: no cover - surfaced below
                submit_error.append(exc)

        submit_thread = threading.Thread(target=submit)
        submit_thread.start()
        self.assertTrue(provider.create_started.wait(timeout=5))

        canceller = self.capability(provider)
        cancel_attempted = threading.Event()
        cancel_error: list[Exception] = []

        def cancel() -> None:
            cancel_attempted.set()
            try:
                canceller.cancel("r1")
            except Exception as exc:
                cancel_error.append(exc)

        cancel_thread = threading.Thread(target=cancel)
        cancel_thread.start()
        self.assertTrue(cancel_attempted.wait(timeout=5))
        self.assertFalse(provider.cancel_called.is_set())

        provider.allow_create.set()
        submit_thread.join(timeout=5)
        cancel_thread.join(timeout=5)
        self.assertFalse(submit_thread.is_alive())
        self.assertFalse(cancel_thread.is_alive())
        self.assertEqual(submit_error, [])
        self.assertEqual(len(cancel_error), 1)
        self.assertIsInstance(cancel_error[0], RuntimeError)

        self.assertEqual(canceller.cancel("r1")["state"], "cancelled")
        self.assertEqual(provider.events, ["create", "cancel"])

    def test_poll_success_wins_a_concurrent_cancel_before_artifact_commit(self):
        provider = BlockingPollProvider()
        poller = self.capability(provider, price_fen=80, budget_fen=100)
        poller.submit({"request_id": "r1"})
        canceller = self.capability(provider, price_fen=80, budget_fen=100)
        poll_result: list[dict] = []
        poll_error: list[Exception] = []

        def poll() -> None:
            try:
                poll_result.append(poller.poll("r1"))
            except Exception as exc:  # pragma: no cover - surfaced below
                poll_error.append(exc)

        poll_thread = threading.Thread(target=poll)
        poll_thread.start()
        self.assertTrue(provider.poll_started.wait(timeout=5))

        cancel_attempted = threading.Event()
        cancel_error: list[Exception] = []

        def cancel() -> None:
            cancel_attempted.set()
            try:
                canceller.cancel("r1")
            except Exception as exc:
                cancel_error.append(exc)

        cancel_thread = threading.Thread(target=cancel)
        cancel_thread.start()
        self.assertTrue(cancel_attempted.wait(timeout=5))
        self.assertFalse(provider.cancel_called.is_set())

        provider.allow_poll.set()
        poll_thread.join(timeout=5)
        cancel_thread.join(timeout=5)
        self.assertFalse(poll_thread.is_alive())
        self.assertFalse(cancel_thread.is_alive())
        self.assertEqual(poll_error, [])
        self.assertEqual(len(cancel_error), 1)
        self.assertIsInstance(cancel_error[0], RuntimeError)
        self.assertEqual(poll_result[0]["state"], "succeeded")
        self.assertEqual(poller.state["spent_fen"], 80)
        self.assertEqual(poller.state["reserved_fen"], 0)
        self.assertEqual(self.store.get(poll_result[0]["artifact_ref"]), b"race-video")

        self.assertEqual(canceller.cancel("r1")["state"], "succeeded")
        self.assertEqual(provider.events, ["poll"])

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

    def test_new_state_persists_execution_policy_with_its_first_snapshot(self):
        state_path = self.root / "state.json"
        cap = self.capability(
            budget_fen=250, price_fen=25, max_retries=3, timeout_polls=7,
        )
        self.assertFalse(state_path.exists())

        cap.submit({"request_id": "r1"})

        persisted = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["execution_policy"], {
            "budget_fen": 250,
            "price_fen": 25,
            "max_retries": 3,
            "timeout_polls": 7,
        })

    def test_recovery_uses_persisted_execution_policy_when_omitted(self):
        cap = self.capability(
            budget_fen=100, price_fen=80, max_retries=1, timeout_polls=2,
        )
        cap.submit({"request_id": "r1"})

        recovered = self.capability()

        self.assertEqual(recovered.budget_fen, 100)
        self.assertEqual(recovered.price_fen, 80)
        self.assertEqual(recovered.max_retries, 1)
        self.assertEqual(recovered.timeout_polls, 2)
        with self.assertRaisesRegex(RuntimeError, "budget_exceeded"):
            recovered.submit({"request_id": "r2"})

    def test_recovery_rejects_conflicting_execution_policy_before_provider_io(self):
        cap = self.capability(
            budget_fen=100, price_fen=80, max_retries=1, timeout_polls=2,
        )
        cap.submit({"request_id": "r1"})
        state_path = self.root / "state.json"
        before = state_path.read_bytes()

        for field, conflicting_value in (
            ("budget_fen", 101),
            ("price_fen", 81),
            ("max_retries", 2),
            ("timeout_polls", 3),
        ):
            with self.subTest(field=field):
                provider = FakeProvider()
                with self.assertRaisesRegex(ValueError, field):
                    self.capability(provider, **{field: conflicting_value})
                self.assertEqual(provider.polls, {})
                self.assertEqual(state_path.read_bytes(), before)

    def test_legacy_state_migrates_execution_policy_and_can_resume(self):
        state_path = self.root / "state.json"
        state_path.write_text(json.dumps({
            "tasks": {"r1": {
                "request_id": "r1", "state": "queued", "poll_count": 0,
                "retry_count": 0, "reserved_fen": 10, "artifact_ref": None,
                "events": [],
            }},
            "reserved_fen": 10,
            "spent_fen": 0,
        }), encoding="utf-8")
        provider = FakeProvider({"r1": [{
            "state": "succeeded", "content": base64.b64encode(b"legacy-video").decode(),
        }]})

        recovered = self.capability(
            provider, budget_fen=20, price_fen=10, max_retries=0, timeout_polls=1,
        )

        self.assertEqual(recovered.state["execution_policy"], {
            "budget_fen": 20,
            "price_fen": 10,
            "max_retries": 0,
            "timeout_polls": 1,
        })
        self.assertEqual(recovered.poll("r1")["state"], "succeeded")
        self.assertEqual(recovered.state["spent_fen"], 10)

    def test_legacy_active_reservation_derives_the_first_persisted_price(self):
        state_path = self.root / "state.json"
        state_path.write_text(json.dumps({
            "tasks": {"r1": {
                "request_id": "r1", "state": "queued", "poll_count": 0,
                "retry_count": 0, "reserved_fen": 10, "artifact_ref": None,
                "events": [],
            }},
            "reserved_fen": 10,
            "spent_fen": 0,
        }), encoding="utf-8")
        provider = FakeProvider({"r1": [{
            "state": "succeeded", "content": base64.b64encode(b"legacy-default-price").decode(),
        }]})

        recovered = self.capability(provider)

        self.assertEqual(recovered.price_fen, 10)
        self.assertEqual(recovered.state["execution_policy"]["price_fen"], 10)
        self.assertEqual(recovered.poll("r1")["state"], "succeeded")
        self.assertEqual(recovered.state["spent_fen"], 10)

    def test_legacy_active_reservation_rejects_a_conflicting_explicit_price(self):
        state_path = self.root / "state.json"
        state_path.write_text(json.dumps({
            "tasks": {"r1": {
                "request_id": "r1", "state": "queued", "poll_count": 0,
                "retry_count": 0, "reserved_fen": 10, "artifact_ref": None,
                "events": [],
            }},
            "reserved_fen": 10,
            "spent_fen": 0,
        }), encoding="utf-8")
        before = state_path.read_bytes()
        provider = mock.Mock(spec=FakeProvider)

        with self.assertRaisesRegex(ValueError, "conflicts with legacy active task reservation"):
            self.capability(provider, price_fen=11)

        self.assertEqual(provider.mock_calls, [])
        self.assertEqual(state_path.read_bytes(), before)

    def test_legacy_active_reservations_must_agree_before_policy_migration(self):
        state_path = self.root / "state.json"
        state_path.write_text(json.dumps({
            "tasks": {
                "r1": {"request_id": "r1", "state": "queued", "reserved_fen": 10},
                "r2": {"request_id": "r2", "state": "running", "reserved_fen": 20},
            },
            "reserved_fen": 30,
            "spent_fen": 0,
        }), encoding="utf-8")
        before = state_path.read_bytes()
        provider = mock.Mock(spec=FakeProvider)

        with self.assertRaisesRegex(ValueError, "do not agree on a price"):
            self.capability(provider)

        self.assertEqual(provider.mock_calls, [])
        self.assertEqual(state_path.read_bytes(), before)

    def test_invalid_execution_policy_is_rejected_before_state_or_provider_io(self):
        invalid_policies = (
            {"budget_fen": -1},
            {"budget_fen": True},
            {"price_fen": 0},
            {"price_fen": -1},
            {"max_retries": -1},
            {"max_retries": True},
            {"timeout_polls": 0},
            {"timeout_polls": float("nan")},
        )
        for index, policy in enumerate(invalid_policies):
            with self.subTest(policy=policy):
                state_path = self.root / f"invalid-policy-{index}.json"
                provider = FakeProvider()
                with self.assertRaises(ValueError):
                    TrustedCapabilitySimulator(state_path, self.store, provider, **policy)
                self.assertFalse(state_path.exists())
                self.assertEqual(provider.polls, {})

    def test_persisted_state_over_execution_policy_budget_is_rejected(self):
        state_path = self.root / "state.json"
        state_path.write_text(json.dumps({
            "tasks": {"r1": {
                "request_id": "r1", "state": "queued", "poll_count": 0,
                "retry_count": 0, "reserved_fen": 80, "artifact_ref": None,
                "submission_state": "submitted", "cancel_requested": False,
                "events": ["submitted"],
            }},
            "reserved_fen": 80, "spent_fen": 21,
            "runs": {}, "completed_runs": {},
            "execution_policy": {
                "budget_fen": 100, "price_fen": 80,
                "max_retries": 1, "timeout_polls": 2,
            },
        }), encoding="utf-8")
        before = state_path.read_bytes()
        provider = FakeProvider()

        with self.assertRaisesRegex(ValueError, "budget totals exceed"):
            self.capability(provider)

        self.assertEqual(provider.polls, {})
        self.assertEqual(state_path.read_bytes(), before)

    def test_recovery_rejects_task_reservation_ledger_mismatches_before_provider_io(self):
        state_path = self.root / "state.json"
        base_task = {
            "request_id": "r1", "state": "queued", "poll_count": 0,
            "retry_count": 0, "reserved_fen": 80, "artifact_ref": None,
            "submission_state": "submitted", "cancel_requested": False,
            "events": ["submitted"],
        }
        policy = {
            "budget_fen": 100, "price_fen": 80,
            "max_retries": 1, "timeout_polls": 2,
        }
        for top_level_reservation in (0, 90):
            with self.subTest(top_level_reservation=top_level_reservation):
                state_path.write_text(json.dumps({
                    "tasks": {"r1": base_task},
                    "reserved_fen": top_level_reservation,
                    "spent_fen": 0,
                    "runs": {},
                    "completed_runs": {},
                    "execution_policy": policy,
                }), encoding="utf-8")
                before = state_path.read_bytes()
                provider = mock.Mock(spec=FakeProvider)

                with self.assertRaisesRegex(ValueError, "task reservations do not match"):
                    self.capability(provider)

                self.assertEqual(provider.mock_calls, [])
                self.assertEqual(state_path.read_bytes(), before)

    def test_recovery_accepts_matching_task_reservation_ledger(self):
        state_path = self.root / "state.json"
        state_path.write_text(json.dumps({
            "tasks": {"r1": {
                "request_id": "r1", "state": "queued", "poll_count": 0,
                "retry_count": 0, "reserved_fen": 80, "artifact_ref": None,
                "submission_state": "submitted", "cancel_requested": False,
                "events": ["submitted"],
            }},
            "reserved_fen": 80,
            "spent_fen": 0,
            "runs": {},
            "completed_runs": {},
            "execution_policy": {
                "budget_fen": 100, "price_fen": 80,
                "max_retries": 1, "timeout_polls": 2,
            },
        }), encoding="utf-8")
        before = state_path.read_bytes()
        provider = FakeProvider({"r1": [{
            "state": "succeeded", "content": base64.b64encode(b"ledger-video").decode(),
        }]})

        recovered = self.capability(provider)
        self.assertEqual(provider.polls, {})
        self.assertEqual(state_path.read_bytes(), before)
        task = recovered.poll("r1")

        self.assertEqual(task["state"], "succeeded")
        self.assertEqual(provider.polls, {"r1": 1})
        self.assertEqual(recovered.state["reserved_fen"], 0)
        self.assertEqual(recovered.state["spent_fen"], 80)

    def test_recovery_rejects_invalid_task_reservation_before_provider_io(self):
        state_path = self.root / "state.json"
        policy = {
            "budget_fen": 100, "price_fen": 10,
            "max_retries": 1, "timeout_polls": 2,
        }
        for reservation in (True, -1, "10"):
            with self.subTest(reservation=reservation):
                state_path.write_text(json.dumps({
                    "tasks": {"r1": {
                        "request_id": "r1", "state": "queued", "poll_count": 0,
                        "retry_count": 0, "reserved_fen": reservation, "artifact_ref": None,
                        "submission_state": "submitted", "cancel_requested": False,
                        "events": ["submitted"],
                    }},
                    "reserved_fen": 0,
                    "spent_fen": 0,
                    "runs": {},
                    "completed_runs": {},
                    "execution_policy": policy,
                }), encoding="utf-8")
                before = state_path.read_bytes()
                provider = mock.Mock(spec=FakeProvider)

                with self.assertRaisesRegex(ValueError, "task reserved_fen"):
                    self.capability(provider)

                self.assertEqual(provider.mock_calls, [])
                self.assertEqual(state_path.read_bytes(), before)

    def test_recovery_rejects_live_task_reservations_that_do_not_match_policy(self):
        state_path = self.root / "state.json"
        policy = {
            "budget_fen": 100, "price_fen": 80,
            "max_retries": 1, "timeout_polls": 2,
        }
        for reservation in (None, 0, 1, 79):
            with self.subTest(reservation=reservation):
                task = {
                    "request_id": "r1", "state": "queued", "poll_count": 0,
                    "retry_count": 0, "artifact_ref": None,
                    "submission_state": "submitted", "cancel_requested": False,
                    "events": ["submitted"],
                }
                if reservation is not None:
                    task["reserved_fen"] = reservation
                state_path.write_text(json.dumps({
                    "tasks": {"r1": task},
                    "reserved_fen": 0 if reservation is None else reservation,
                    "spent_fen": 0,
                    "runs": {},
                    "completed_runs": {},
                    "execution_policy": policy,
                }), encoding="utf-8")
                before = state_path.read_bytes()
                provider = mock.Mock(spec=FakeProvider)

                with self.assertRaisesRegex(ValueError, "non-terminal task reservation"):
                    self.capability(provider)

                self.assertEqual(provider.mock_calls, [])
                self.assertEqual(state_path.read_bytes(), before)

    def test_recovery_rejects_a_terminal_task_that_retains_a_reservation(self):
        state_path = self.root / "state.json"
        state_path.write_text(json.dumps({
            "tasks": {"r1": {
                "request_id": "r1", "state": "succeeded", "poll_count": 1,
                "retry_count": 0, "reserved_fen": 80, "artifact_ref": None,
                "submission_state": "submitted", "cancel_requested": False,
                "events": ["submitted", "succeeded"],
            }},
            "reserved_fen": 80,
            "spent_fen": 0,
            "runs": {},
            "completed_runs": {},
            "execution_policy": {
                "budget_fen": 100, "price_fen": 80,
                "max_retries": 1, "timeout_polls": 2,
            },
        }), encoding="utf-8")
        before = state_path.read_bytes()
        provider = mock.Mock(spec=FakeProvider)

        with self.assertRaisesRegex(ValueError, "terminal task must not retain"):
            self.capability(provider)

        self.assertEqual(provider.mock_calls, [])
        self.assertEqual(state_path.read_bytes(), before)

    def test_save_rejects_an_in_memory_task_reservation_ledger_mismatch(self):
        cap = self.capability(price_fen=80, budget_fen=100)
        cap.submit({"request_id": "r1"})
        state_path = self.root / "state.json"
        before = state_path.read_bytes()
        cap.state["reserved_fen"] = 0

        with self.assertRaisesRegex(ValueError, "task reservations do not match"):
            cap._save()

        self.assertEqual(state_path.read_bytes(), before)

    def test_legacy_task_missing_reservation_is_zero_only_when_top_level_is_zero(self):
        state_path = self.root / "state.json"
        state_path.write_text(json.dumps({
            "tasks": {"r1": {"request_id": "r1", "state": "succeeded"}},
            "reserved_fen": 0,
            "spent_fen": 0,
        }), encoding="utf-8")

        recovered = self.capability()

        self.assertEqual(recovered.poll("r1")["state"], "succeeded")
        persisted = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["reserved_fen"], 0)
        self.assertNotIn("reserved_fen", persisted["tasks"]["r1"])

    def test_invalid_persisted_execution_policy_is_rejected_before_provider_io(self):
        invalid_policies = (
            {"budget_fen": 100, "price_fen": 10, "max_retries": 1},
            {
                "budget_fen": 100, "price_fen": True,
                "max_retries": 1, "timeout_polls": 2,
            },
            {
                "budget_fen": 100, "price_fen": 10, "max_retries": 1,
                "timeout_polls": 2, "unexpected": "value",
            },
        )
        for index, policy in enumerate(invalid_policies):
            with self.subTest(policy=policy):
                state_path = self.root / f"invalid-persisted-policy-{index}.json"
                state_path.write_text(json.dumps({
                    "tasks": {}, "reserved_fen": 0, "spent_fen": 0,
                    "runs": {}, "completed_runs": {}, "execution_policy": policy,
                }), encoding="utf-8")
                before = state_path.read_bytes()
                provider = FakeProvider()

                with self.assertRaises(ValueError):
                    TrustedCapabilitySimulator(state_path, self.store, provider)

                self.assertEqual(provider.polls, {})
                self.assertEqual(state_path.read_bytes(), before)

    def test_legacy_task_without_fingerprint_cannot_be_resubmitted(self):
        state_path = self.root / "state.json"
        state_path.write_text(json.dumps({
            "tasks": {"r1": {
                "request_id": "r1", "state": "queued", "reserved_fen": 100,
            }},
            "reserved_fen": 100,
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

    def test_legacy_timeout_boolean_reservation_is_rejected_without_rewriting_state(self):
        state_path = self.root / "state.json"
        state_path.write_text(json.dumps({
            "tasks": {"r1": {
                "request_id": "r1", "state": "timed_out", "poll_count": 2,
                "retry_count": 0, "reserved_fen": True, "artifact_ref": None,
                "events": ["submitted", "running", "timed_out"],
            }},
            "reserved_fen": 1,
            "spent_fen": 0,
        }), encoding="utf-8")
        before = state_path.read_bytes()
        provider = mock.Mock(spec=FakeProvider)

        with self.assertRaisesRegex(ValueError, "legacy timeout budget state is inconsistent"):
            self.capability(provider)

        self.assertEqual(provider.mock_calls, [])
        self.assertEqual(state_path.read_bytes(), before)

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

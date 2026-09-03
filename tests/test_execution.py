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

    def __init__(self, *, clock=None, first_create_elapsed_ms: int = 0,
                 retry_create_elapsed_ms: int = 0) -> None:
        super().__init__()
        self.clock = clock
        self.first_create_elapsed_ms = first_create_elapsed_ms
        self.retry_create_elapsed_ms = retry_create_elapsed_ms
        self.create_calls: list[str] = []
        self.raise_once = True

    def create(self, task_id: str) -> None:
        self.create_calls.append(task_id)
        super().create(task_id)
        if self.raise_once:
            self.raise_once = False
            if self.clock is not None:
                self.clock.advance(self.first_create_elapsed_ms)
            raise ConnectionError("response lost after provider accepted create")
        if self.clock is not None:
            self.clock.advance(self.retry_create_elapsed_ms)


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


class ManualClock:
    """Deterministic non-blocking clock used by durable scheduler tests."""

    def __init__(self, now_ms: int = 0) -> None:
        self.now_ms = now_ms

    def __call__(self) -> int:
        return self.now_ms

    def advance(self, delta_ms: int) -> None:
        self.now_ms += delta_ms


class PollThenRaiseProvider(FakeProvider):
    """Raise once at the provider boundary, then return a scripted result."""

    def __init__(self, response: dict, *, clock: ManualClock | None = None,
                 first_poll_elapsed_ms: int = 0) -> None:
        super().__init__()
        self.response = response
        self.clock = clock
        self.first_poll_elapsed_ms = first_poll_elapsed_ms
        self.poll_calls = 0
        self.raise_once = True

    def poll(self, task_id: str) -> dict:
        self.poll_calls += 1
        if self.raise_once:
            self.raise_once = False
            if self.clock is not None:
                self.clock.advance(self.first_poll_elapsed_ms)
            raise ConnectionError("poll transport unavailable")
        return dict(self.response)


class AdvancingPollProvider(FakeProvider):
    """Advance the injected clock while a fake provider poll is in flight."""

    def __init__(self, scripts: dict[str, list[dict]], clock: ManualClock,
                 elapsed_ms: int) -> None:
        super().__init__(scripts)
        self.clock = clock
        self.elapsed_ms = elapsed_ms

    def poll(self, task_id: str) -> dict:
        self.clock.advance(self.elapsed_ms)
        return super().poll(task_id)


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

    def test_pending_create_reconciliation_refreshes_due_after_provider_returns(self):
        clock = ManualClock(5_000)
        provider = CreateThenRaiseProvider(
            clock=clock, first_create_elapsed_ms=1_000,
            retry_create_elapsed_ms=500,
        )
        cap = self.capability(
            provider, clock_ms=clock, poll_interval_ms=300,
        )

        with self.assertRaisesRegex(ConnectionError, "response lost"):
            cap.submit({"request_id": "r1"})

        persisted = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(clock(), 6_000)
        self.assertEqual(persisted["tasks"]["r1"]["next_poll_at_epoch_ms"], 6_300)
        recovered = self.capability(provider, clock_ms=clock)
        self.assertIsNone(recovered.poll_if_due("r1"))
        self.assertEqual(provider.create_calls, ["r1"])

        clock.advance(300)
        running = recovered.poll_if_due("r1")

        self.assertEqual(clock(), 6_800)
        self.assertEqual(provider.create_calls, ["r1", "r1"])
        self.assertEqual(provider.polls, {"r1": 1})
        self.assertEqual(running["state"], "running")
        self.assertEqual(running["next_poll_at_epoch_ms"], 7_100)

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
        self.assertEqual(
            persisted["state_format"],
            TrustedCapabilitySimulator.STATE_FORMAT,
        )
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

    def test_new_state_persists_scheduling_policy_and_initial_due(self):
        state_path = self.root / "state.json"
        clock = ManualClock(1_234)
        cap = self.capability(
            clock_ms=clock,
            poll_interval_ms=250,
            retry_backoff_base_ms=40,
            retry_backoff_cap_ms=160,
        )

        cap.submit({"request_id": "r1"})

        persisted = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["scheduling_policy"], {
            "poll_interval_ms": 250,
            "retry_backoff_base_ms": 40,
            "retry_backoff_cap_ms": 160,
        })
        self.assertEqual(persisted["tasks"]["r1"]["next_poll_at_epoch_ms"], 1_234)
        self.assertEqual(cap.next_poll("r1"), 1_234)

    def test_recovery_uses_persisted_scheduling_policy_and_rejects_conflicts(self):
        state_path = self.root / "state.json"
        clock = ManualClock(2_000)
        cap = self.capability(
            clock_ms=clock,
            poll_interval_ms=300,
            retry_backoff_base_ms=25,
            retry_backoff_cap_ms=100,
        )
        cap.submit({"request_id": "r1"})
        before = state_path.read_bytes()

        recovered = self.capability(clock_ms=clock)
        self.assertEqual(recovered.poll_interval_ms, 300)
        self.assertEqual(recovered.retry_backoff_base_ms, 25)
        self.assertEqual(recovered.retry_backoff_cap_ms, 100)
        self.assertEqual(recovered.next_poll("r1"), 2_000)
        self.assertEqual(state_path.read_bytes(), before)

        for field, conflicting_value in (
            ("poll_interval_ms", 301),
            ("retry_backoff_base_ms", 26),
            ("retry_backoff_cap_ms", 101),
        ):
            with self.subTest(field=field):
                provider = mock.Mock(spec=FakeProvider)
                with self.assertRaisesRegex(ValueError, field):
                    self.capability(
                        provider, clock_ms=clock,
                        **{field: conflicting_value},
                    )
                self.assertEqual(provider.mock_calls, [])
                self.assertEqual(state_path.read_bytes(), before)

    def test_invalid_scheduling_policy_is_rejected_before_state_or_provider_io(self):
        invalid_policies = (
            {"poll_interval_ms": -1},
            {"poll_interval_ms": True},
            {"retry_backoff_base_ms": 1.5},
            {"retry_backoff_cap_ms": "100"},
            {"retry_backoff_base_ms": 101, "retry_backoff_cap_ms": 100},
        )
        for index, policy in enumerate(invalid_policies):
            with self.subTest(policy=policy):
                state_path = self.root / f"invalid-scheduling-policy-{index}.json"
                provider = mock.Mock(spec=FakeProvider)
                with self.assertRaises(ValueError):
                    TrustedCapabilitySimulator(
                        state_path, self.store, provider,
                        clock_ms=ManualClock(), **policy,
                    )
                self.assertFalse(state_path.exists())
                self.assertEqual(provider.mock_calls, [])

    def test_invalid_persisted_scheduling_policy_is_rejected_without_rewriting_state(self):
        state_path = self.root / "invalid-persisted-scheduling-policy.json"
        state_path.write_text(json.dumps({
            "tasks": {}, "reserved_fen": 0, "spent_fen": 0,
            "runs": {}, "completed_runs": {},
            "execution_policy": {
                "budget_fen": 100, "price_fen": 10,
                "max_retries": 1, "timeout_polls": 2,
            },
            "scheduling_policy": {
                "poll_interval_ms": 10,
                "retry_backoff_base_ms": 20,
            },
        }), encoding="utf-8")
        before = state_path.read_bytes()
        provider = mock.Mock(spec=FakeProvider)

        with self.assertRaises(ValueError):
            TrustedCapabilitySimulator(state_path, self.store, provider)

        self.assertEqual(provider.mock_calls, [])
        self.assertEqual(state_path.read_bytes(), before)

    def test_in_memory_schedule_tampering_is_rejected_before_force_poll_or_save(self):
        clock = ManualClock(1_000)
        provider = mock.Mock(spec=FakeProvider)
        provider.poll.return_value = {
            "state": "running",
        }
        cap = self.capability(provider, clock_ms=clock)
        cap.submit({"request_id": "r1"})
        before = (self.root / "state.json").read_bytes()

        cap.state["tasks"]["r1"]["next_poll_at_epoch_ms"] = True
        with self.assertRaisesRegex(ValueError, "next_poll_at_epoch_ms"):
            cap.poll("r1")
        self.assertEqual(provider.poll.call_count, 0)
        self.assertEqual((self.root / "state.json").read_bytes(), before)

        cap.state["tasks"]["r1"]["next_poll_at_epoch_ms"] = 1_000
        cap.state["scheduling_policy"]["poll_interval_ms"] = True
        with self.assertRaisesRegex(ValueError, "scheduling policy"):
            cap._save()
        self.assertEqual((self.root / "state.json").read_bytes(), before)

    def test_poll_if_due_is_a_noop_before_due_and_polls_once_at_due(self):
        clock = ManualClock(1_000)
        provider = FakeProvider({"r1": [
            {"state": "running"},
            {"state": "succeeded", "content": base64.b64encode(b"scheduled").decode()},
        ]})
        cap = self.capability(provider, clock_ms=clock, poll_interval_ms=100)
        cap.submit({"request_id": "r1"})

        running = cap.poll_if_due("r1")
        self.assertIsNotNone(running)
        self.assertEqual(running["state"], "running")
        self.assertEqual(running["next_poll_at_epoch_ms"], 1_100)
        self.assertEqual(provider.polls, {"r1": 1})
        before = (self.root / "state.json").read_bytes()

        clock.advance(99)
        self.assertIsNone(cap.poll_if_due("r1"))
        self.assertEqual(cap.next_poll("r1"), 1_100)
        self.assertEqual(provider.polls, {"r1": 1})
        self.assertEqual((self.root / "state.json").read_bytes(), before)

        clock.advance(1)
        succeeded = cap.poll_if_due("r1")
        self.assertIsNotNone(succeeded)
        self.assertEqual(succeeded["state"], "succeeded")
        self.assertEqual(provider.polls, {"r1": 2})
        self.assertIsNone(succeeded["next_poll_at_epoch_ms"])
        self.assertIsNone(cap.next_poll("r1"))

    def test_poll_if_due_schedules_from_provider_completion_time(self):
        clock = ManualClock(1_000)
        provider = AdvancingPollProvider(
            {"r1": [{"state": "running"}]}, clock, elapsed_ms=250,
        )
        cap = self.capability(provider, clock_ms=clock, poll_interval_ms=100)
        cap.submit({"request_id": "r1"})

        running = cap.poll_if_due("r1")

        self.assertEqual(clock(), 1_250)
        self.assertEqual(running["state"], "running")
        self.assertEqual(running["next_poll_at_epoch_ms"], 1_350)
        clock.advance(99)
        self.assertIsNone(cap.poll_if_due("r1"))
        self.assertEqual(provider.polls, {"r1": 1})

    def test_poll_transport_error_persists_future_due_across_restart(self):
        clock = ManualClock(5_000)
        provider = PollThenRaiseProvider({
            "state": "succeeded",
            "content": base64.b64encode(b"after-transport-error").decode(),
        }, clock=clock, first_poll_elapsed_ms=1_000)
        cap = self.capability(provider, clock_ms=clock, poll_interval_ms=300)
        cap.submit({"request_id": "r1"})

        with self.assertRaisesRegex(ConnectionError, "transport unavailable"):
            cap.poll_if_due("r1")
        self.assertEqual(provider.poll_calls, 1)
        persisted = json.loads((self.root / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(persisted["tasks"]["r1"]["poll_count"], 1)
        self.assertEqual(persisted["tasks"]["r1"]["next_poll_at_epoch_ms"], 6_300)
        before = (self.root / "state.json").read_bytes()

        recovered = self.capability(provider, clock_ms=clock)
        self.assertEqual(recovered.next_poll("r1"), 6_300)
        self.assertIsNone(recovered.poll_if_due("r1"))
        self.assertEqual(provider.poll_calls, 1)
        self.assertEqual((self.root / "state.json").read_bytes(), before)

        clock.advance(300)
        resumed = recovered.poll_if_due("r1")
        self.assertEqual(resumed["state"], "succeeded")
        self.assertEqual(provider.poll_calls, 2)

    def test_timeout_provisional_attempt_recovers_without_a_second_provider_poll(self):
        clock = ManualClock(8_000)
        provider = FakeProvider({"r1": [{"state": "running"}]})
        cap = self.capability(provider, clock_ms=clock, timeout_polls=1)
        cap.submit({"request_id": "r1"})
        self.assertEqual(cap.poll("r1")["poll_count"], 1)

        state_path = self.root / "state.json"
        snapshot = json.loads(state_path.read_text(encoding="utf-8"))
        snapshot["tasks"]["r1"]["poll_count"] = 2
        state_path.write_text(json.dumps(snapshot), encoding="utf-8")
        resumed_provider = mock.Mock(spec=FakeProvider)
        recovered = self.capability(resumed_provider, clock_ms=clock, timeout_polls=1)

        timed_out = recovered.poll("r1")
        self.assertEqual(timed_out["state"], "failed")
        self.assertEqual(timed_out["error"], "timeout")
        self.assertEqual(timed_out["poll_count"], 2)
        self.assertEqual(resumed_provider.mock_calls, [])

    def test_provider_blank_or_non_string_error_is_normalized(self):
        for index, raw_error in enumerate((None, False, 0, {}, " ")):
            with self.subTest(raw_error=raw_error):
                provider = FakeProvider({"r1": [{"state": "failed", "error": raw_error}]})
                capability = TrustedCapabilitySimulator(
                    self.root / f"provider-error-{index}.json", self.store, provider,
                    max_retries=0,
                )
                capability.submit({"request_id": "r1"})
                task = capability.poll("r1")
                self.assertEqual(task["state"], "failed")
                self.assertEqual(task["error"], "provider_error")

    def test_transient_retry_uses_exponential_backoff_cap_and_survives_restart(self):
        clock = ManualClock(7_000)
        provider = FakeProvider({"r1": [
            {"state": "transient_error", "error": "first"},
            {"state": "transient_error", "error": "second"},
            {"state": "transient_error", "error": "third"},
            {"state": "succeeded", "content": base64.b64encode(b"retry-ok").decode()},
        ]})
        cap = self.capability(
            provider, clock_ms=clock, poll_interval_ms=999,
            retry_backoff_base_ms=200, retry_backoff_cap_ms=500, max_retries=4,
        )
        cap.submit({"request_id": "r1"})

        first = cap.poll_if_due("r1")
        self.assertEqual(first["state"], "queued")
        self.assertEqual(first["retry_count"], 1)
        self.assertEqual(first["next_poll_at_epoch_ms"], 7_200)
        before = (self.root / "state.json").read_bytes()
        clock.advance(199)
        self.assertIsNone(cap.poll_if_due("r1"))
        self.assertEqual(provider.polls, {"r1": 1})
        self.assertEqual((self.root / "state.json").read_bytes(), before)

        clock.advance(1)
        second = cap.poll_if_due("r1")
        self.assertEqual(second["retry_count"], 2)
        self.assertEqual(second["next_poll_at_epoch_ms"], 7_600)

        clock.advance(400)
        third = cap.poll_if_due("r1")
        self.assertEqual(third["retry_count"], 3)
        self.assertEqual(third["next_poll_at_epoch_ms"], 8_100)
        self.assertIn("retry:3", third["events"])

        recovered = self.capability(provider, clock_ms=clock)
        self.assertEqual(recovered.next_poll("r1"), 8_100)
        clock.advance(499)
        self.assertIsNone(recovered.poll_if_due("r1"))
        self.assertEqual(provider.polls, {"r1": 3})
        clock.advance(1)
        succeeded = recovered.poll_if_due("r1")
        self.assertEqual(succeeded["state"], "succeeded")
        self.assertEqual(provider.polls, {"r1": 4})
        self.assertIsNone(succeeded["next_poll_at_epoch_ms"])

    def test_terminal_cancel_retry_exhaustion_and_timeout_clear_due(self):
        def make(name: str, provider: FakeProvider, clock: ManualClock, **kwargs):
            return TrustedCapabilitySimulator(
                self.root / f"{name}.json", self.store, provider,
                clock_ms=clock, **kwargs,
            )

        success_clock = ManualClock(10)
        success = make(
            "terminal-success", FakeProvider({"s": [{
                "state": "succeeded", "content": base64.b64encode(b"ok").decode(),
            }]}), success_clock,
        )
        success.submit({"request_id": "s"})
        success_task = success.poll_if_due("s")
        self.assertEqual(success_task["state"], "succeeded")
        self.assertIsNone(success_task["next_poll_at_epoch_ms"])

        cancel_clock = ManualClock(20)
        cancelled = make("terminal-cancel", FakeProvider(), cancel_clock)
        cancelled.submit({"request_id": "c"})
        cancelled_task = cancelled.cancel("c")
        self.assertEqual(cancelled_task["state"], "cancelled")
        self.assertIsNone(cancelled_task["next_poll_at_epoch_ms"])

        retry_clock = ManualClock(30)
        exhausted = make(
            "terminal-retry", FakeProvider({"e": [{"state": "failed", "error": "down"}]}),
            retry_clock, max_retries=0,
        )
        exhausted.submit({"request_id": "e"})
        exhausted_task = exhausted.poll_if_due("e")
        self.assertEqual(exhausted_task["state"], "failed")
        self.assertIsNone(exhausted_task["next_poll_at_epoch_ms"])

        timeout_clock = ManualClock(40)
        timed_out = make(
            "terminal-timeout", FakeProvider({"t": [{"state": "running"}]}),
            timeout_clock, timeout_polls=1, poll_interval_ms=1,
        )
        timed_out.submit({"request_id": "t"})
        self.assertEqual(timed_out.poll_if_due("t")["state"], "running")
        timeout_clock.advance(1)
        timeout_task = timed_out.poll_if_due("t")
        self.assertEqual(timeout_task["state"], "failed")
        self.assertEqual(timeout_task["error"], "timeout")
        self.assertIsNone(timeout_task["next_poll_at_epoch_ms"])

    def test_pending_cancellation_fences_due_and_forced_polls(self):
        clock = ManualClock(50)
        provider = FakeProvider()
        provider.cancel = mock.Mock(side_effect=ConnectionError("cancel unavailable"))
        cap = self.capability(provider, clock_ms=clock)
        cap.submit({"request_id": "r1"})

        with self.assertRaisesRegex(ConnectionError, "cancel unavailable"):
            cap.cancel("r1")
        before = (self.root / "state.json").read_bytes()
        self.assertTrue(cap.state["tasks"]["r1"]["cancel_requested"])

        with self.assertRaisesRegex(RuntimeError, "pending cancellation intent"):
            cap.poll_if_due("r1")
        with self.assertRaisesRegex(RuntimeError, "pending cancellation intent"):
            cap.poll("r1")
        self.assertEqual(provider.polls, {"r1": 0})
        self.assertEqual((self.root / "state.json").read_bytes(), before)

        provider.cancel.side_effect = None
        self.assertEqual(cap.cancel("r1")["state"], "cancelled")

    def test_legacy_live_task_missing_due_migrates_to_immediate_due(self):
        state_path = self.root / "legacy-live.json"
        state_path.write_text(json.dumps({
            "tasks": {"r1": {
                "request_id": "r1", "state": "queued", "poll_count": 0,
                "retry_count": 0, "reserved_fen": 10, "artifact_ref": None,
                "events": [],
            }},
            "reserved_fen": 10,
            "spent_fen": 0,
        }), encoding="utf-8")
        clock = ManualClock(9_000)
        provider = FakeProvider({"r1": [{
            "state": "succeeded", "content": base64.b64encode(b"legacy").decode(),
        }]})

        recovered = TrustedCapabilitySimulator(
            state_path, self.store, provider, clock_ms=clock,
            budget_fen=20, price_fen=10, max_retries=0, timeout_polls=1,
            poll_interval_ms=100,
        )

        self.assertEqual(recovered.next_poll("r1"), 0)
        persisted = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["tasks"]["r1"]["next_poll_at_epoch_ms"], 0)
        self.assertEqual(recovered.poll_if_due("r1")["state"], "succeeded")
        self.assertEqual(provider.polls, {"r1": 1})

    def test_legacy_state_with_scheduler_due_but_missing_policy_fails_closed(self):
        state_path = self.root / "legacy-mixed-scheduler.json"
        state_path.write_text(json.dumps({
            "tasks": {"r1": {
                "request_id": "r1", "state": "queued", "poll_count": 0,
                "retry_count": 0, "reserved_fen": 10, "artifact_ref": None,
                "next_poll_at_epoch_ms": 100,
            }},
            "reserved_fen": 10, "spent_fen": 0,
        }), encoding="utf-8")
        before = state_path.read_bytes()
        provider = mock.Mock(spec=FakeProvider)

        with self.assertRaisesRegex(ValueError, "scheduling_policy is required"):
            TrustedCapabilitySimulator(state_path, self.store, provider)

        self.assertEqual(provider.mock_calls, [])
        self.assertEqual(state_path.read_bytes(), before)

    def test_persisted_policy_live_task_missing_due_fails_closed_without_rewriting_state(self):
        state_path = self.root / "persisted-policy-missing-due.json"
        state_path.write_text(json.dumps({
            "tasks": {"r1": {
                "request_id": "r1", "state": "queued", "poll_count": 0,
                "retry_count": 0, "reserved_fen": 10, "artifact_ref": None,
                "submission_state": "submitted", "cancel_requested": False,
                "events": ["submitted"],
            }},
            "reserved_fen": 10, "spent_fen": 0, "runs": {}, "completed_runs": {},
            "execution_policy": {
                "budget_fen": 100, "price_fen": 10,
                "max_retries": 1, "timeout_polls": 2,
            },
            "scheduling_policy": {
                "poll_interval_ms": 100,
                "retry_backoff_base_ms": 20,
                "retry_backoff_cap_ms": 100,
            },
        }), encoding="utf-8")
        before = state_path.read_bytes()
        provider = mock.Mock(spec=FakeProvider)

        with self.assertRaisesRegex(ValueError, "next_poll_at_epoch_ms"):
            TrustedCapabilitySimulator(state_path, self.store, provider)

        self.assertEqual(provider.mock_calls, [])
        self.assertEqual(state_path.read_bytes(), before)

    def test_scheduler_state_missing_execution_policy_fails_closed_without_rebinding(self):
        state_path = self.root / "missing-execution-policy.json"
        seed = TrustedCapabilitySimulator(state_path, self.store, FakeProvider())
        seed.submit({"request_id": "r1"})
        snapshot = json.loads(state_path.read_text(encoding="utf-8"))
        snapshot.pop("execution_policy")
        state_path.write_text(json.dumps(snapshot), encoding="utf-8")
        before = state_path.read_bytes()
        provider = mock.Mock(spec=FakeProvider)

        with self.assertRaisesRegex(ValueError, "execution_policy"):
            TrustedCapabilitySimulator(state_path, self.store, provider)

        self.assertEqual(provider.mock_calls, [])
        self.assertEqual(state_path.read_bytes(), before)

    def test_terminal_task_with_non_null_due_fails_closed_without_rewriting_state(self):
        state_path = self.root / "terminal-non-null-due.json"
        state_path.write_text(json.dumps({
            "tasks": {"r1": {
                "request_id": "r1", "state": "succeeded", "poll_count": 1,
                "retry_count": 0, "reserved_fen": 0, "artifact_ref": None,
                "submission_state": "submitted", "cancel_requested": False,
                "next_poll_at_epoch_ms": 123, "events": ["succeeded"],
            }},
            "reserved_fen": 0, "spent_fen": 0, "runs": {}, "completed_runs": {},
            "execution_policy": {
                "budget_fen": 100, "price_fen": 10,
                "max_retries": 1, "timeout_polls": 2,
            },
            "scheduling_policy": {
                "poll_interval_ms": 100,
                "retry_backoff_base_ms": 20,
                "retry_backoff_cap_ms": 100,
            },
        }), encoding="utf-8")
        before = state_path.read_bytes()
        provider = mock.Mock(spec=FakeProvider)

        with self.assertRaisesRegex(ValueError, "terminal task next_poll_at_epoch_ms"):
            TrustedCapabilitySimulator(state_path, self.store, provider)

        self.assertEqual(provider.mock_calls, [])
        self.assertEqual(state_path.read_bytes(), before)

    def test_invalid_clock_values_fail_before_persisting_or_provider_io(self):
        clocks = (
            object(),
            lambda: True,
            lambda: -1,
            lambda: 1.5,
            lambda: "100",
        )
        for index, clock in enumerate(clocks):
            with self.subTest(clock=clock):
                state_path = self.root / f"invalid-clock-{index}.json"
                provider = mock.Mock(spec=FakeProvider)
                with self.assertRaisesRegex(ValueError, "clock_ms"):
                    TrustedCapabilitySimulator(
                        state_path, self.store, provider, clock_ms=clock,
                    )
                self.assertFalse(state_path.exists())
                self.assertEqual(provider.mock_calls, [])

        legacy_path = self.root / "invalid-clock-legacy.json"
        legacy_path.write_text(json.dumps({
            "tasks": {"r1": {
                "request_id": "r1", "state": "queued", "poll_count": 0,
                "retry_count": 0, "reserved_fen": 10, "artifact_ref": None,
                "events": [],
            }},
            "reserved_fen": 10, "spent_fen": 0,
        }), encoding="utf-8")
        before = legacy_path.read_bytes()
        provider = mock.Mock(spec=FakeProvider)
        with self.assertRaisesRegex(ValueError, "clock_ms"):
            TrustedCapabilitySimulator(
                legacy_path, self.store, provider, clock_ms=lambda: -1,
            )
        self.assertEqual(legacy_path.read_bytes(), before)
        self.assertEqual(provider.mock_calls, [])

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
        # The matching legacy snapshot is accepted, then upgraded with the
        # durable scheduler policy and immediately-due timestamp.
        self.assertNotEqual(state_path.read_bytes(), before)
        migrated = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(migrated["scheduling_policy"], {
            "poll_interval_ms": 0,
            "retry_backoff_base_ms": 0,
            "retry_backoff_cap_ms": 0,
        })
        self.assertEqual(migrated["tasks"]["r1"]["next_poll_at_epoch_ms"], 0)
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
        self.assertEqual(persisted["tasks"]["r1"]["poll_count"], 0)
        self.assertEqual(persisted["tasks"]["r1"]["retry_count"], 0)
        self.assertEqual(persisted["tasks"]["r1"]["events"], [])
        self.assertIsNone(persisted["tasks"]["r1"]["artifact_ref"])
        self.assertEqual(persisted["tasks"]["r1"]["submission_state"], "submitted")
        self.assertFalse(persisted["tasks"]["r1"]["cancel_requested"])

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

    def test_current_task_lifecycle_corruption_fails_closed_before_provider_io(self):
        """Current-format task fields are validated as one recovery invariant."""

        state_path = self.root / "state.json"
        seed = self.capability(price_fen=10, budget_fen=100)
        seed.submit({"request_id": "r1", "prompt": "seed"})
        baseline = json.loads(state_path.read_text(encoding="utf-8"))

        def make_corrupt(kind: str) -> dict:
            snapshot = json.loads(json.dumps(baseline))
            task = snapshot["tasks"]["r1"]
            if kind == "unknown_state":
                task["state"] = "zombie"
            elif kind == "non_string_state":
                task["state"] = ["running"]
            elif kind == "negative_poll":
                task["poll_count"] = -1
            elif kind == "boolean_poll":
                task["poll_count"] = True
            elif kind == "negative_retry":
                task["retry_count"] = -1
            elif kind == "boolean_retry":
                task["retry_count"] = True
            elif kind == "poll_exceeds_timeout":
                task["poll_count"] = seed.timeout_polls + 2
            elif kind == "events_not_list":
                task["events"] = "submitted"
            elif kind == "events_empty":
                task["events"] = []
            elif kind == "key_mismatch":
                task["request_id"] = "different"
            elif kind == "scheduled_without_fingerprints":
                task.pop("request_fingerprint")
                task.pop("semantic_fingerprint")
            elif kind == "bad_artifact":
                task["state"] = "succeeded"
                task["reserved_fen"] = 0
                task["artifact_ref"] = "artifact://sha256/not-a-digest"
                snapshot["reserved_fen"] = 0
                snapshot["spent_fen"] = 0
            elif kind == "missing_error":
                task["state"] = "failed"
                task["reserved_fen"] = 0
                task.pop("error", None)
                task["next_poll_at_epoch_ms"] = None
                snapshot["reserved_fen"] = 0
                snapshot["spent_fen"] = 0
            elif kind == "pending_running":
                task["state"] = "running"
                task["submission_state"] = "pending"
            elif kind == "null_submission_state":
                task["submission_state"] = None
            elif kind == "pending_without_intent":
                task["submission_state"] = "pending"
                task["events"] = ["submitted"]
            elif kind == "cancel_without_intent":
                task["cancel_requested"] = True
            elif kind == "terminal_event_tail":
                task["state"] = "succeeded"
                task["reserved_fen"] = 0
                task["artifact_ref"] = self.store.put(b"terminal-event-tail")
                task["next_poll_at_epoch_ms"] = None
                task["events"].append("running")
                snapshot["reserved_fen"] = 0
                snapshot["spent_fen"] = seed.price_fen
            elif kind == "terminal_without_due":
                task["state"] = "succeeded"
                task["reserved_fen"] = 0
                task["artifact_ref"] = self.store.put(b"terminal-without-due")
                task.pop("next_poll_at_epoch_ms")
                snapshot["reserved_fen"] = 0
                snapshot["spent_fen"] = seed.price_fen
            elif kind == "current_timed_out":
                task["state"] = "timed_out"
            else:  # pragma: no cover - protects the test table itself
                raise AssertionError(kind)
            return snapshot

        for kind in (
            "unknown_state", "non_string_state", "negative_poll", "boolean_poll",
            "negative_retry", "boolean_retry", "poll_exceeds_timeout",
            "events_not_list", "events_empty", "key_mismatch",
            "scheduled_without_fingerprints", "bad_artifact",
            "missing_error", "pending_running",
            "null_submission_state", "pending_without_intent",
            "cancel_without_intent", "terminal_event_tail", "terminal_without_due",
            "current_timed_out",
        ):
            with self.subTest(kind=kind):
                snapshot = make_corrupt(kind)
                state_path.write_text(
                    json.dumps(snapshot, ensure_ascii=False, sort_keys=True),
                    encoding="utf-8",
                )
                before = state_path.read_bytes()
                provider = mock.Mock(spec=FakeProvider)
                with self.assertRaises(ValueError):
                    TrustedCapabilitySimulator(state_path, self.store, provider)
                self.assertEqual(provider.mock_calls, [])
                self.assertEqual(state_path.read_bytes(), before)

    def test_in_memory_task_lifecycle_tamper_is_rejected_before_provider_io(self):
        provider = mock.Mock(spec=FakeProvider)
        provider.create.return_value = None
        cap = self.capability(provider)
        cap.submit({"request_id": "r1"})
        provider.reset_mock()
        before = (self.root / "state.json").read_bytes()
        cap.state["tasks"]["r1"]["state"] = "zombie"

        for operation in (
            lambda: cap.submit({"request_id": "r1"}),
            lambda: cap.poll("r1"),
            lambda: cap.cancel("r1"),
        ):
            with self.assertRaisesRegex(ValueError, "unsupported state"):
                operation()
        self.assertEqual(provider.mock_calls, [])
        self.assertEqual((self.root / "state.json").read_bytes(), before)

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

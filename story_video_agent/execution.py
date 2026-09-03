"""Deterministic trusted-capability simulator for integration and recovery tests."""
from __future__ import annotations

import base64
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Callable, Iterator
from uuid import uuid4

from .artifact_lineage import (
    RUN_STAGES,
    artifact_sha256_from_ref,
    build_artifact_descriptor,
    build_quality_evidence,
    build_stage_receipt,
    build_video_execution_profile,
    build_video_run,
    canonical_json_sha256,
    quality_evidence_sha256,
    stage_receipt_sha256,
    validate_video_run,
)
from .control_plan import validate_pipeline_control_plans
from .pipeline_validation import validate_video_pipeline
from .run_journal import (
    build_run_checkpoint,
    validate_run_checkpoint,
    validate_run_checkpoint_transition,
)
from .rust_bridge import prepare_rust_execution


_STATE_THREAD_LOCKS: dict[str, threading.RLock] = {}
_STATE_THREAD_LOCKS_GUARD = threading.Lock()


class ArtifactStore:
    """Content-addressed immutable storage used by the capability simulator."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def put(self, content: bytes) -> str:
        digest = hashlib.sha256(content).hexdigest()
        target = self.root / digest
        if target.exists():
            self._verify_existing_target(target, content)
            return f"artifact://sha256/{digest}"

        descriptor, temporary_name = tempfile.mkstemp(
            dir=self.root, prefix=f".{digest}.", suffix=".tmp",
        )
        temporary: Path | None = Path(temporary_name)
        try:
            # Keep the digest target invisible until all bytes are flushed.
            # A failed write can therefore not poison a future content lookup.
            with os.fdopen(descriptor, "wb") as file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            try:
                # ``os.replace`` would make a concurrently discovered digest
                # collision silently overwrite the first artifact.  A hard
                # link gives this content-addressed store a no-clobber atomic
                # publication primitive: either this fully-fsynced temporary
                # file gains the digest name, or an existing publisher wins.
                # The temporary and target are deliberately in one directory,
                # so the link is on the same filesystem.
                os.link(temporary, target)
            except FileExistsError:
                self._verify_existing_target(target, content)
            else:
                self._fsync_directory()
        finally:
            if temporary is not None:
                try:
                    temporary.unlink()
                except FileNotFoundError:
                    pass
        return f"artifact://sha256/{digest}"

    @staticmethod
    def _verify_existing_target(target: Path, content: bytes) -> None:
        """Fail closed if a pre-existing digest name has different bytes."""

        if target.read_bytes() != content:
            raise RuntimeError("artifact digest collision")

    def _fsync_directory(self) -> None:
        """Persist the artifact directory entry where the platform allows it."""

        if os.name == "nt":
            return
        try:
            descriptor = os.open(self.root, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(descriptor)
        except OSError:
            pass
        finally:
            os.close(descriptor)

    def get(self, ref: str) -> bytes:
        # Parse the complete lowercase-hex reference before joining it to the
        # filesystem root.  A length/prefix-only check would allow path
        # separators or traversal characters into the storage lookup.
        digest = artifact_sha256_from_ref(ref)
        content = (self.root / digest).read_bytes()
        if hashlib.sha256(content).hexdigest() != digest:
            raise RuntimeError("artifact integrity check failed")
        return content


class SimulatedMediaProcessor:
    """Models media ownership and operation order without pretending to encode video."""

    @staticmethod
    def crop(content: bytes, start: float, end: float) -> bytes:
        if start < 0 or end <= start:
            raise ValueError("invalid crop range")
        return content + f"|crop:{start:g}-{end:g}".encode()

    @staticmethod
    def supplement(content: bytes, segments: list[dict[str, Any]]) -> bytes:
        result = content
        for segment in segments:
            result += f"|supplement:{segment['segment_id']}:{segment['duration_seconds']:g}".encode()
        return result

    @staticmethod
    def concatenate(parts: list[bytes]) -> bytes:
        if not parts:
            raise ValueError("at least one media part is required")
        return b"|concat|".join(parts)


class FakeProvider:
    """Scriptable fake HTTP provider. Each poll consumes one scripted response."""

    def __init__(self, scripts: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.scripts = scripts or {}
        self.polls: dict[str, int] = {}
        self.cancelled: set[str] = set()

    def create(self, task_id: str) -> None:
        self.polls.setdefault(task_id, 0)

    def poll(self, task_id: str) -> dict[str, Any]:
        if task_id in self.cancelled:
            return {"state": "cancelled"}
        script = self.scripts.get(task_id, [
            {"state": "running"},
            {"state": "succeeded", "content": base64.b64encode(b"fake-video").decode()},
        ])
        index = self.polls.get(task_id, 0)
        self.polls[task_id] = index + 1
        return dict(script[min(index, len(script) - 1)])

    def cancel(self, task_id: str) -> None:
        self.cancelled.add(task_id)


class ConcurrentStateUpdateError(RuntimeError):
    """A stale simulator instance tried to overwrite newer durable state."""


class TrustedCapabilitySimulator:
    """Simulates the Rust boundary: persistence, budget, retry, cancellation and artifacts."""

    STATE_FORMAT_FIELD = "state_format"
    STATE_FORMAT = "trusted-capability-simulator-state/v1"
    LEGACY_TASK_COMPAT_FIELD = "legacy_lifecycle_compat"

    # Keep persisted task states aligned with media-gateway-task-status/v1.  A
    # timeout is a failed task with a machine-readable reason, not a sixth wire
    # status: the Rust gateway exposes bounded polling as a Timeout error.
    TERMINAL = {"succeeded", "failed", "cancelled"}
    TASK_STATES = frozenset({"queued", "running", *TERMINAL})
    # The simulator's cost and retry limits are part of one durable state
    # snapshot.  They cannot be changed by constructing a new instance after a
    # reservation has been written.  Production policy belongs in the Rust
    # capability's transactional store; this only protects the local test
    # simulator from silently weakening its own controls on recovery.
    DEFAULT_EXECUTION_POLICY = {
        "budget_fen": 10_000,
        "price_fen": 100,
        "max_retries": 2,
        "timeout_polls": 5,
    }
    _EXECUTION_POLICY_MINIMUMS = {
        "budget_fen": 0,
        "price_fen": 1,
        "max_retries": 0,
        "timeout_polls": 1,
    }
    # Scheduling is intentionally a separate durable policy.  ``poll()`` stays
    # an explicit/force operation for compatibility; callers that need a
    # non-blocking worker loop use ``poll_if_due()``.  Zero defaults preserve
    # the historical immediate simulator behavior while allowing tests and
    # future workers to opt into durable intervals/backoff.
    DEFAULT_SCHEDULING_POLICY = {
        "poll_interval_ms": 0,
        "retry_backoff_base_ms": 0,
        "retry_backoff_cap_ms": 0,
    }
    _SCHEDULING_POLICY_MINIMUMS = {
        "poll_interval_ms": 0,
        "retry_backoff_base_ms": 0,
        "retry_backoff_cap_ms": 0,
    }

    def __init__(self, state_path: Path, store: ArtifactStore, provider: FakeProvider,
                 *, budget_fen: int | None = None, price_fen: int | None = None,
                 max_retries: int | None = None, timeout_polls: int | None = None,
                 poll_interval_ms: int | None = None,
                 retry_backoff_base_ms: int | None = None,
                 retry_backoff_cap_ms: int | None = None,
                 clock_ms: Callable[[], int] | None = None) -> None:
        self.state_path = Path(state_path)
        self.store = store
        self.provider = provider
        if clock_ms is not None and not callable(clock_ms):
            raise ValueError("clock_ms must be callable")
        self._clock_ms = clock_ms if clock_ms is not None else self._default_clock_ms
        # Validate the injected clock before loading or migrating a persisted
        # snapshot.  A bad clock must not let constructor-time compatibility
        # migration rewrite state and only fail later at the first submit.
        self._now_ms()
        requested_policy = self._validate_requested_execution_policy({
            "budget_fen": budget_fen,
            "price_fen": price_fen,
            "max_retries": max_retries,
            "timeout_polls": timeout_polls,
        })
        requested_scheduling_policy = self._validate_requested_scheduling_policy({
            "poll_interval_ms": poll_interval_ms,
            "retry_backoff_base_ms": retry_backoff_base_ms,
            "retry_backoff_cap_ms": retry_backoff_cap_ms,
        })
        self._state_fingerprint: str | None = None
        self.state = self._load()
        state_was_persisted = self._state_fingerprint is not None
        normalized = self._normalize_state()
        self._state_format_current = self._read_state_format()
        if state_was_persisted and self._state_format_current:
            self._validate_current_state_policy_fields()
        lifecycle_migrated = self._migrate_legacy_task_lifecycle_fields()
        migrated = self._migrate_legacy_timeout_tasks()
        # Retired timeout records no longer own a reservation. Normalize them
        # before deriving a one-time policy price from any live legacy task.
        policy_migrated = self._bind_execution_policy(requested_policy)
        scheduling_policy_migrated = self._bind_scheduling_policy(
            requested_scheduling_policy,
        )
        migrated_submission_state = self._migrate_legacy_submission_states()
        migrated_schedule = self._migrate_legacy_schedule_fields(
            allow_legacy_live_fields=scheduling_policy_migrated,
        )
        self._validate_task_lifecycle()
        self._validate_state_budget_totals()
        self._validate_scheduling_state()
        state_format_migrated = self._mark_state_format()
        # Do not create an empty state file merely by constructing a simulator.
        # Its policy is still included in the first snapshot that is actually
        # persisted.  Existing state files, including legacy task-only files,
        # are upgraded immediately so a later process cannot choose a new
        # budget/retry policy for their outstanding work.
        if state_was_persisted and (
                normalized or lifecycle_migrated or policy_migrated or scheduling_policy_migrated or migrated
                or migrated_submission_state or migrated_schedule or state_format_migrated):
            self._save()

    def get_run_checkpoint(self, run_id: str) -> dict[str, Any] | None:
        """Load one resumable simulator-only run checkpoint, if present."""

        self._ensure_state_current()
        self._validate_task_lifecycle()
        checkpoint = self.state["runs"].get(run_id)
        if checkpoint is None:
            return None
        checked = validate_run_checkpoint(deepcopy(checkpoint))
        if checked["run_id"] != run_id:
            raise ValueError("simulator run checkpoint key does not match its run_id")
        self._validate_checkpoint_task_bindings(checked)
        self._validate_active_request_ownership(checked)
        return checked

    def save_run_checkpoint(self, checkpoint: dict[str, Any]) -> dict[str, Any]:
        """Atomically persist the next immutable revision of one local run.

        Checkpoints live in the same JSON document as task reservations.  The
        simulator therefore never writes a second journal that could disagree
        with its own task state after a process interruption.  This is local
        at-least-once replay support, not a claim of provider exactly-once
        execution.
        """

        self._ensure_state_current()
        self._validate_task_lifecycle()
        checked = validate_run_checkpoint(checkpoint)
        self._validate_checkpoint_task_bindings(checked)
        self._validate_active_request_ownership(checked)
        run_id = checked["run_id"]
        if run_id in self.state["completed_runs"]:
            raise ValueError("cannot update a completed simulated video run")
        existing = self.state["runs"].get(run_id)
        if existing is not None:
            previous = validate_run_checkpoint(existing)
            if previous["run_id"] != run_id:
                raise ValueError("simulator run checkpoint key does not match its run_id")
            checked = validate_run_checkpoint_transition(existing, checked)
        elif checked["revision"] != 1:
            raise ValueError("new checkpoint revision must be one")
        self.state["runs"][run_id] = deepcopy(checked)
        self._save()
        return deepcopy(checked)

    def get_completed_video_run(self, run_id: str) -> dict[str, Any] | None:
        """Return one terminal local run manifest without re-submitting work."""

        record = self.get_completed_video_run_record(run_id)
        return None if record is None else record["run"]

    def get_completed_video_run_record(self, run_id: str) -> dict[str, Any] | None:
        """Return the terminal manifest plus its immutable submission flag.

        The flag is simulator bookkeeping rather than part of the public
        video-run manifest, which records lineage rather than call history.
        """

        self._ensure_state_current()
        run = self.state["completed_runs"].get(run_id)
        if run is None:
            return None
        if isinstance(run, dict) and set(run) == {"run", "submitted"}:
            if not isinstance(run["submitted"], bool):
                raise ValueError("completed simulated run submitted flag must be boolean")
            checked = validate_video_run(deepcopy(run["run"]))
            if checked["run_id"] != run_id:
                raise ValueError("completed simulator run key does not match its run_id")
            return {
                "run": checked,
                "submitted": run["submitted"],
            }
        # The journal feature is pre-alpha. Retain read compatibility with an
        # early local state file that stored the manifest directly.
        checked = validate_video_run(deepcopy(run))
        if checked["run_id"] != run_id:
            raise ValueError("completed simulator run key does not match its run_id")
        return {"run": checked, "submitted": True}

    def complete_video_run(
        self, run: dict[str, Any], *, pipeline: dict[str, Any], submitted: bool,
    ) -> dict[str, Any]:
        """Atomically replace an active checkpoint with a terminal manifest."""

        checked = validate_video_run(run, pipeline=pipeline)
        if not isinstance(submitted, bool):
            raise ValueError("completed simulated run submitted flag must be boolean")
        run_id = checked["run_id"]
        existing = self.get_completed_video_run_record(run_id)
        if existing is not None:
            previous = existing["run"]
            if canonical_json_sha256(previous) != canonical_json_sha256(checked):
                raise ValueError("run_id is already bound to a different terminal manifest")
            if existing["submitted"] != submitted:
                raise ValueError("run_id is already bound to a different submitted state")
            return deepcopy(previous)
        checkpoint = self.state["runs"].get(run_id)
        if checkpoint is None:
            raise ValueError("terminal run requires an active checkpoint")
        checked_checkpoint = validate_run_checkpoint(checkpoint)
        if checked_checkpoint["run_id"] != run_id:
            raise ValueError("simulator run checkpoint key does not match its run_id")
        self._validate_checkpoint_task_bindings(checked_checkpoint)
        for profile in checked_checkpoint["execution_profiles"]:
            task = self.state["tasks"].get(profile["request_id"])
            if task is not None and task.get("state") not in self.TERMINAL:
                raise ValueError("terminal run cannot retain a non-terminal simulator task")
        if checked_checkpoint["pipeline_sha256"] != checked["pipeline_sha256"]:
            raise ValueError("terminal run pipeline hash does not match checkpoint")
        if checked_checkpoint["state"] != checked["state"] or checked_checkpoint["next_stage"] is not None:
            raise ValueError("terminal run must be converted from a terminal checkpoint")
        if checked_checkpoint["current_request_id"] is not None:
            raise ValueError("terminal checkpoint cannot retain a current request")
        for field in ("execution_profiles", "receipts", "quality_evidence", "latest_artifact"):
            if checked_checkpoint[field] != checked[field]:
                raise ValueError(f"terminal run {field} does not match its checkpoint")
        self.state["completed_runs"][run_id] = {
            "run": deepcopy(checked),
            "submitted": submitted,
        }
        del self.state["runs"][run_id]
        self._save()
        return deepcopy(checked)

    def request_run_cancel(self, run_id: str) -> dict[str, Any]:
        """Durably request cancellation of a resumable simulator run.

        The next resume looks up the checkpoint-owned request ID before it
        calls the provider simulator, preventing a cancellation from being
        applied to a later unrelated request.
        """

        checkpoint = self.get_run_checkpoint(run_id)
        if checkpoint is None:
            if self.get_completed_video_run(run_id) is not None:
                raise ValueError("simulated video run is already terminal")
            raise KeyError("unknown simulated video run")
        # A process can stop after a terminal receipt is durably written but
        # before it moves that checkpoint into ``completed_runs``.  There is
        # no live work left to cancel in that state; let the normal resume
        # path finalize the terminal manifest without trying to revise it.
        if checkpoint["state"] != "running":
            return checkpoint
        if checkpoint["cancel_requested"]:
            return checkpoint
        checkpoint["cancel_requested"] = True
        checkpoint["revision"] += 1
        return self.save_run_checkpoint(checkpoint)

    def submit(self, request: dict[str, Any], *, idempotency_key: str | None = None) -> dict[str, Any]:
        """Create one task for a canonical request, rejecting ambiguous retries.

        ``request_id`` remains the primary task identifier.  An explicit
        ``idempotency_key`` additionally permits equivalent requests with a
        different request ID to reuse the first task without persisting the raw
        key in the state file.
        """
        self._ensure_state_current()
        self._validate_task_lifecycle()
        if not isinstance(request, dict):
            raise ValueError("request must be an object")
        request_id = request.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            raise ValueError("request_id is required")
        request_fingerprint = self._canonical_sha256(request)
        semantic_fingerprint = self._canonical_sha256({
            name: value for name, value in request.items() if name != "request_id"
        })
        idempotency_fingerprint = self._idempotency_key_fingerprint(idempotency_key)
        existing = self.state["tasks"].get(request_id)
        if existing:
            if existing.get("request_fingerprint") != request_fingerprint:
                raise ValueError("request_id is already bound to a different request")
            return dict(self._dispatch_pending_task(existing))
        if idempotency_fingerprint is not None:
            existing = self._task_for_idempotency_key(idempotency_fingerprint)
            if existing:
                if existing.get("semantic_fingerprint") != semantic_fingerprint:
                    raise ValueError("idempotency_key is already bound to a different request")
                return dict(self._dispatch_pending_task(existing))
        if self.state["reserved_fen"] + self.state["spent_fen"] + self.price_fen > self.budget_fen:
            raise RuntimeError("budget_exceeded")
        now_ms = self._now_ms()
        task = {"request_id": request_id, "state": "queued", "poll_count": 0,
                "retry_count": 0, "reserved_fen": self.price_fen, "artifact_ref": None,
                "request_fingerprint": request_fingerprint,
                "semantic_fingerprint": semantic_fingerprint,
                "idempotency_key_fingerprint": idempotency_fingerprint,
                self.LEGACY_TASK_COMPAT_FIELD: False,
                "submission_state": "pending",
                "cancel_requested": False,
                "next_poll_at_epoch_ms": now_ms,
                "events": ["submission_intent"]}
        self.state["tasks"][request_id] = task
        self.state["reserved_fen"] += self.price_fen
        # Persist the reservation and idempotent submission intent before the
        # provider boundary.  If the provider accepts a create but its reply
        # is lost, restart can reconcile the same request ID rather than
        # reserve and submit a second task.
        self._save()
        return dict(self._dispatch_pending_task(task))

    def poll(self, request_id: str) -> dict[str, Any]:
        """Force one immediate provider poll, preserving legacy semantics."""

        with self._state_write_lock():
            self._ensure_state_current_locked()
            result = self._poll_locked(request_id, respect_schedule=False)
            assert result is not None
            return result

    def next_poll(self, request_id: str) -> int | None:
        """Return the durable wake-up time for a task without provider I/O.

        This is an observation, not a worker lease. Callers must still use
        ``poll_if_due`` to perform the due check and provider operation under
        the simulator's single-writer fence.
        """

        with self._state_write_lock():
            self._ensure_state_current_locked()
            self._validate_task_lifecycle()
            self._validate_scheduling_policy_state()
            self._validate_scheduling_state()
            task = self._task(request_id)
            if task["state"] in self.TERMINAL:
                return None
            due = task.get("next_poll_at_epoch_ms", 0)
            self._validate_poll_timestamp(due, terminal=False)
            return due

    def poll_if_due(self, request_id: str) -> dict[str, Any] | None:
        """Poll at most once when the persisted wake-up time has arrived.

        An early call returns ``None`` without changing the state or touching
        the provider. ``poll`` remains available for explicit/manual forcing;
        scheduler workers should use this method and arrange their own wake-up
        loop instead of sleeping while holding the state lock.
        """

        with self._state_write_lock():
            self._ensure_state_current_locked()
            self._validate_task_lifecycle()
            self._validate_scheduling_policy_state()
            self._validate_scheduling_state()
            task = self._task(request_id)
            if task["state"] in self.TERMINAL:
                return dict(task)
            now_ms = self._now_ms()
            due = task.get("next_poll_at_epoch_ms", 0)
            self._validate_poll_timestamp(due, terminal=False)
            if due > now_ms:
                return None
            return self._poll_locked(
                request_id, respect_schedule=True, now_ms=now_ms,
            )

    def _poll_locked(
        self, request_id: str, *, respect_schedule: bool,
        now_ms: int | None = None,
    ) -> dict[str, Any] | None:
        """Run one poll while the caller owns the state write lock."""

        self._validate_task_lifecycle()
        task = self._task(request_id)
        # Validate the durable scheduling fields even for forced ``poll()``.
        # Force mode bypasses the due comparison, not integrity checks; it
        # must never turn a malformed timestamp into a silently repaired one.
        self._validate_scheduling_policy_state()
        self._validate_scheduling_state()
        if task["state"] in self.TERMINAL:
            return dict(task)
        # A durable cancellation intent fences both forced and due-aware poll
        # paths until ``cancel()`` successfully reconciles the provider.  Do
        # not let a failed cancel transport race into a success/charge.
        if task.get("cancel_requested"):
            raise RuntimeError("simulator task has a pending cancellation intent")
        # Recovery can observe the provisional pre-provider snapshot from the
        # timeout attempt itself.  Finalize that durable intent before another
        # increment; otherwise the next save would exceed the validated counter
        # bound and leave the task permanently unable to reach its terminal state.
        if task["poll_count"] == self.timeout_polls + 1:
            self._finish_timeout(task, lock_held=True)
            return dict(task)
        if now_ms is None:
            now_ms = self._now_ms()
        if respect_schedule:
            due = task.get("next_poll_at_epoch_ms", 0)
            self._validate_poll_timestamp(due, terminal=False)
            if due > now_ms:
                return None
        if task.get("submission_state") == "pending":
            task = self._dispatch_pending_task_locked(request_id)
            # A reconciliation create can itself take time.  Refresh the
            # timestamp before reserving the next poll window so a scheduler
            # never bases the post-create poll due on an already stale due
            # check from before the provider call.
            now_ms = self._schedule_now(now_ms)
        task["poll_count"] += 1
        # Persist the attempt and a provisional next wake-up before crossing
        # the provider boundary. If execution stops at this boundary, recovery
        # still retains the consumed attempt; an ordinary transport exception
        # below refreshes this due time from when the call actually returned.
        task["next_poll_at_epoch_ms"] = self._next_poll_at(now_ms)
        self._save_locked()
        if task["poll_count"] > self.timeout_polls:
            self._finish_timeout(task, lock_held=True)
            return dict(task)
        try:
            response = self.provider.poll(request_id)
            state = response.get("state")
        except Exception:
            # The provider outcome is unknown, so do not increment retry_count
            # or manufacture a terminal result.  The call did return locally,
            # however, so schedule from that completion time rather than from
            # its potentially stale start time.  Do not catch BaseException:
            # process-stop tests intentionally preserve the pre-I/O snapshot.
            task["next_poll_at_epoch_ms"] = self._next_poll_at(
                self._schedule_now(now_ms)
            )
            self._save_locked()
            raise
        completed_now = self._schedule_now(now_ms)
        if state in {"queued", "running"}:
            task["state"] = state
            task["next_poll_at_epoch_ms"] = self._next_poll_at(completed_now)
            task["events"].append(state)
        elif state == "succeeded":
            try:
                content = base64.b64decode(response["content"], validate=True)
            except Exception as exc:
                self._retry_or_fail(
                    task, f"invalid_download:{exc.__class__.__name__}",
                    now_ms=completed_now, lock_held=True,
                )
            else:
                task["artifact_ref"] = self.store.put(content)
                self._finish(task, "succeeded", charge=True, lock_held=True)
        elif state == "cancelled":
            self._finish(task, "cancelled", charge=False, lock_held=True)
        elif state in {"transient_error", "failed"}:
            self._retry_or_fail(
                task, response.get("error"),
                now_ms=completed_now, lock_held=True,
            )
        else:
            self._retry_or_fail(
                task, "unknown_provider_state", now_ms=completed_now, lock_held=True,
            )
        self._save_locked()
        return dict(task)

    def _next_poll_at(self, now_ms: int) -> int:
        return now_ms + self.poll_interval_ms

    def _schedule_now(self, started_ms: int) -> int:
        """Use completion time without allowing a wall-clock rollback to
        shorten the already persisted provisional delay."""

        return max(started_ms, self._now_ms())

    def _retry_or_fail(self, task: dict[str, Any], error: Any, *,
                       now_ms: int | None = None,
                       lock_held: bool = False) -> None:
        if now_ms is None:
            now_ms = self._now_ms()
        # Provider adapters may omit or blank an error detail.  Persist a
        # stable non-empty cause so a terminal failed task still satisfies the
        # recovery invariant and does not turn a provider response into an
        # unwriteable local snapshot.
        if not isinstance(error, str) or not error.strip():
            error = "provider_error"
        task["events"].append(f"error:{error}")
        if task["retry_count"] < self.max_retries:
            task["retry_count"] += 1
            task["state"] = "queued"
            task["next_poll_at_epoch_ms"] = now_ms + self._retry_delay_ms(task["retry_count"])
            task["events"].append(f"retry:{task['retry_count']}")
        else:
            task["error"] = error
            self._finish(task, "failed", charge=False, lock_held=lock_held)

    def cancel(self, request_id: str) -> dict[str, Any]:
        # Keep the local state lock across the provider cancellation call.  In
        # this simulator that is the single-writer fence: a concurrent submit
        # cannot observe a pending task and create it after cancellation.
        with self._state_write_lock():
            self._ensure_state_current_locked()
            self._validate_task_lifecycle()
            self._validate_scheduling_policy_state()
            self._validate_scheduling_state()
            task = self._task(request_id)
            if task["state"] not in self.TERMINAL:
                if not task.get("cancel_requested"):
                    task["cancel_requested"] = True
                    task["events"].append("cancel_intent")
                    self._save_locked()
                self.provider.cancel(request_id)
                self._finish(task, "cancelled", charge=False, lock_held=True)
            return dict(task)

    def _finish_timeout(self, task: dict[str, Any], *, lock_held: bool = False) -> None:
        """Record timeout using the v1-compatible failed status and reason."""
        task["error"] = "timeout"
        task["events"].append("error:timeout")
        self._finish(task, "failed", charge=False, lock_held=lock_held)

    def _finish(self, task: dict[str, Any], state: str, *, charge: bool,
                lock_held: bool = False) -> None:
        if task["reserved_fen"]:
            self.state["reserved_fen"] -= task["reserved_fen"]
            if charge:
                self.state["spent_fen"] += task["reserved_fen"]
        task["reserved_fen"] = 0
        task["state"] = state
        # Terminal tasks must never be re-enqueued after a restart.  Old
        # terminal snapshots may omit this simulator-only field, but all new
        # terminal transitions explicitly clear it.
        task["next_poll_at_epoch_ms"] = None
        task["events"].append(state)
        if lock_held:
            self._save_locked()
        else:
            self._save()

    def _task(self, request_id: str) -> dict[str, Any]:
        try:
            return self.state["tasks"][request_id]
        except KeyError as exc:
            raise KeyError("unknown request_id") from exc

    @classmethod
    def _validate_requested_execution_policy(cls, values: dict[str, Any]) -> dict[str, int]:
        """Validate only explicitly supplied constructor policy overrides."""

        requested: dict[str, int] = {}
        for field, value in values.items():
            if value is not None:
                requested[field] = cls._validate_execution_policy_value(field, value)
        return requested

    @classmethod
    def _validate_execution_policy_value(cls, field: str, value: Any) -> int:
        if field not in cls.DEFAULT_EXECUTION_POLICY:
            raise ValueError("unsupported simulator execution policy field")
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"execution policy {field} must be a non-boolean integer")
        if value < cls._EXECUTION_POLICY_MINIMUMS[field]:
            raise ValueError(
                f"execution policy {field} must be at least "
                f"{cls._EXECUTION_POLICY_MINIMUMS[field]}"
            )
        return value

    @classmethod
    def _validate_execution_policy(cls, value: Any) -> dict[str, int]:
        if not isinstance(value, dict) or set(value) != set(cls.DEFAULT_EXECUTION_POLICY):
            raise ValueError("simulator execution_policy has invalid fields")
        return {
            field: cls._validate_execution_policy_value(field, value[field])
            for field in cls.DEFAULT_EXECUTION_POLICY
        }

    @classmethod
    def _validate_requested_scheduling_policy(
        cls, values: dict[str, Any],
    ) -> dict[str, int]:
        """Validate only explicitly supplied scheduler policy overrides."""

        requested: dict[str, int] = {}
        for field, value in values.items():
            if value is not None:
                requested[field] = cls._validate_scheduling_policy_value(field, value)
        return requested

    @classmethod
    def _validate_scheduling_policy_value(cls, field: str, value: Any) -> int:
        if field not in cls.DEFAULT_SCHEDULING_POLICY:
            raise ValueError("unsupported simulator scheduling policy field")
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"scheduling policy {field} must be a non-boolean integer")
        if value < cls._SCHEDULING_POLICY_MINIMUMS[field]:
            raise ValueError(
                f"scheduling policy {field} must be at least "
                f"{cls._SCHEDULING_POLICY_MINIMUMS[field]}"
            )
        return value

    @classmethod
    def _validate_scheduling_policy(cls, value: Any) -> dict[str, int]:
        if (not isinstance(value, dict)
                or set(value) != set(cls.DEFAULT_SCHEDULING_POLICY)):
            raise ValueError("simulator scheduling_policy has invalid fields")
        policy = {
            field: cls._validate_scheduling_policy_value(field, value[field])
            for field in cls.DEFAULT_SCHEDULING_POLICY
        }
        if policy["retry_backoff_cap_ms"] < policy["retry_backoff_base_ms"]:
            raise ValueError(
                "scheduling policy retry_backoff_cap_ms must be at least base_ms"
            )
        return policy

    def _bind_scheduling_policy(self, requested: dict[str, int]) -> bool:
        """Bind scheduler settings to the durable snapshot exactly once."""

        if "scheduling_policy" not in self.state:
            if self._state_format_current:
                raise ValueError(
                    "current simulator state requires scheduling_policy"
                )
            # A scheduler-aware task proves that this snapshot was already
            # written by a newer format.  Rebinding a missing policy in that
            # case could silently replace a deleted/tampered policy with
            # caller defaults, so only truly pre-scheduler task-only states
            # are eligible for the compatibility migration below.
            if any(
                    isinstance(task, dict)
                    and "next_poll_at_epoch_ms" in task
                    for task in self.state["tasks"].values()
            ):
                raise ValueError(
                    "simulator scheduling_policy is required for scheduled tasks"
                )
            policy = {
                field: requested.get(field, default)
                for field, default in self.DEFAULT_SCHEDULING_POLICY.items()
            }
            # A base without an explicit cap is a useful fixed-delay shorthand;
            # never infer this for an already persisted policy.
            if ("retry_backoff_base_ms" in requested
                    and "retry_backoff_cap_ms" not in requested):
                policy["retry_backoff_cap_ms"] = requested["retry_backoff_base_ms"]
            policy = self._validate_scheduling_policy(policy)
            self.state["scheduling_policy"] = policy
            migrated = True
        else:
            policy = self._validate_scheduling_policy(self.state["scheduling_policy"])
            conflicts = [
                field for field, requested_value in requested.items()
                if requested_value != policy[field]
            ]
            if conflicts:
                raise ValueError(
                    "scheduling policy conflicts with persisted state: "
                    + ", ".join(sorted(conflicts))
                )
            migrated = False

        self.poll_interval_ms = policy["poll_interval_ms"]
        self.retry_backoff_base_ms = policy["retry_backoff_base_ms"]
        self.retry_backoff_cap_ms = policy["retry_backoff_cap_ms"]
        return migrated

    def _validate_scheduling_policy_state(self) -> None:
        """Ensure the in-memory policy still matches the bound snapshot."""

        policy = self._validate_scheduling_policy(self.state.get("scheduling_policy"))
        bound = {
            "poll_interval_ms": self.poll_interval_ms,
            "retry_backoff_base_ms": self.retry_backoff_base_ms,
            "retry_backoff_cap_ms": self.retry_backoff_cap_ms,
        }
        if policy != bound:
            raise ValueError("simulator scheduling_policy changed after binding")

    @staticmethod
    def _default_clock_ms() -> int:
        return time.time_ns() // 1_000_000

    def _now_ms(self) -> int:
        value = self._clock_ms()
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("clock_ms must return a non-negative integer")
        return value

    def _retry_delay_ms(self, retry_count: int) -> int:
        """Calculate bounded deterministic exponential retry delay."""

        if retry_count <= 0 or self.retry_backoff_base_ms == 0:
            return 0
        cap = self.retry_backoff_cap_ms
        base = self.retry_backoff_base_ms
        if base >= cap:
            return cap
        doublings = retry_count - 1
        # Once the shift could exceed the cap, avoid constructing a huge int
        # from potentially corrupted persisted retry counters.
        if doublings >= cap.bit_length():
            return cap
        return min(base << doublings, cap)

    def _bind_execution_policy(self, requested: dict[str, int]) -> bool:
        """Bind constructor settings to durable state without silent overrides.

        Legacy snapshots did not contain an execution policy.  They inherit the
        explicitly supplied settings (or current defaults) exactly once. An
        outstanding legacy reservation is historical price evidence, so its
        unique amount becomes the initial price unless the caller supplied the
        same value. A state that already has a policy is authoritative:
        recovery may omit settings, but a conflicting explicit setting would
        weaken or otherwise reinterpret existing work, so it is rejected before
        provider I/O.
        """

        if "execution_policy" not in self.state:
            if self._state_format_current:
                raise ValueError(
                    "current simulator state requires execution_policy"
                )
            # The scheduler was introduced after the execution policy.  A
            # state that already persisted scheduler configuration cannot be
            # an execution-policy-era legacy snapshot, so rebinding its
            # missing budget/retry controls from caller defaults would weaken
            # a partially written or hand-edited state.
            if "scheduling_policy" in self.state:
                raise ValueError(
                    "simulator execution_policy is required for scheduled tasks"
                )
            legacy_price = self._legacy_active_reservation_price()
            requested_price = requested.get("price_fen")
            if (legacy_price is not None and requested_price is not None
                    and requested_price != legacy_price):
                raise ValueError(
                    "execution policy price_fen conflicts with legacy active task reservation"
                )
            policy = {
                field: requested.get(field, default)
                for field, default in self.DEFAULT_EXECUTION_POLICY.items()
            }
            if legacy_price is not None:
                policy["price_fen"] = legacy_price
            policy = self._validate_execution_policy(policy)
            self.state["execution_policy"] = policy
            migrated = True
        else:
            policy = self._validate_execution_policy(self.state["execution_policy"])
            conflicts = [
                field for field, requested_value in requested.items()
                if requested_value != policy[field]
            ]
            if conflicts:
                raise ValueError(
                    "execution policy conflicts with persisted state: "
                    + ", ".join(sorted(conflicts))
                )
            migrated = False

        self.budget_fen = policy["budget_fen"]
        self.price_fen = policy["price_fen"]
        self.max_retries = policy["max_retries"]
        self.timeout_polls = policy["timeout_polls"]
        return migrated

    def _legacy_active_reservation_price(self) -> int | None:
        """Return the single reservation price usable to migrate a legacy state.

        Before ``execution_policy`` existed, a caller could restart the local
        simulator with a different constructor price. If live reservations do
        not all agree, no safe single price exists for the new durable policy;
        fail before state publication rather than silently repricing work.
        """

        prices: set[int] = set()
        for task in self.state["tasks"].values():
            if not isinstance(task, dict):
                raise ValueError("simulator task must be an object")
            if task.get("state") in self.TERMINAL:
                continue
            reservation = task.get("reserved_fen", 0)
            if (isinstance(reservation, bool) or not isinstance(reservation, int)
                    or reservation <= 0):
                raise ValueError("legacy active task must retain a positive reservation")
            prices.add(reservation)
        if len(prices) > 1:
            raise ValueError("legacy active task reservations do not agree on a price")
        return next(iter(prices), None)

    def _validate_state_budget_totals(self) -> None:
        """Reject snapshots whose durable ledger is invalid or internally inconsistent.

        ``reserved_fen`` is deliberately duplicated: it gives a cheap aggregate
        for admission, while each task retains the reservation that must be
        settled exactly once.  A recovered snapshot must make the two views
        agree.  Silently rebuilding the aggregate would hide partial writes or
        tampering and could let a later submission bypass the budget limit.
        """

        reserved = self.state["reserved_fen"]
        spent = self.state["spent_fen"]
        if (isinstance(reserved, bool) or not isinstance(reserved, int) or reserved < 0
                or isinstance(spent, bool) or not isinstance(spent, int) or spent < 0):
            raise ValueError("simulator state budget totals must be non-negative integers")
        task_reserved = 0
        for task in self.state["tasks"].values():
            # Old terminal task records did not always retain a reservation
            # field. Their only safe compatible interpretation is zero. Live
            # tasks are created at one fixed execution-policy price, so an
            # aggregate match alone is not sufficient: coordinated edits could
            # otherwise lower both the detail and aggregate before admission.
            reservation = task.get("reserved_fen", 0)
            if (isinstance(reservation, bool) or not isinstance(reservation, int)
                    or reservation < 0):
                raise ValueError("simulator task reserved_fen must be a non-negative integer")
            if task.get("state") in self.TERMINAL:
                if reservation != 0:
                    raise ValueError("simulator terminal task must not retain a reservation")
            elif reservation != self.price_fen:
                raise ValueError(
                    "simulator non-terminal task reservation must match execution policy"
                )
            task_reserved += reservation
        if task_reserved != reserved:
            raise ValueError(
                "simulator state task reservations do not match reserved_fen"
            )
        if reserved + spent > self.budget_fen:
            raise ValueError("simulator state budget totals exceed execution policy")

    @staticmethod
    def _validate_task_digest(value: Any, field: str) -> None:
        if (not isinstance(value, str) or len(value) != 64
                or any(character not in "0123456789abcdef" for character in value)):
            raise ValueError(f"simulator task {field} must be a lowercase SHA-256 digest")

    def _validate_task_lifecycle(self) -> None:
        """Reject task snapshots that cannot safely resume provider work.

        The simulator state has no external schema because it predates the
        durable run journal.  Its lifecycle fields nevertheless decide whether
        a recovery may cross create/poll/cancel boundaries.  Validate them
        together rather than letting malformed counters or an unknown state
        fall through to a provider call.  Missing legacy fields are filled by
        ``_migrate_legacy_task_lifecycle_fields`` before this method runs.
        """

        tasks = self.state.get("tasks")
        if not isinstance(tasks, dict):
            raise ValueError("simulator state tasks must be an object")
        if self._state_format_current:
            self._validate_state_format()
        for task_id, task in tasks.items():
            if not isinstance(task_id, str) or not task_id:
                raise ValueError("simulator task key must be a non-empty string")
            if not isinstance(task, dict):
                raise ValueError("simulator task must be an object")
            if (self._state_format_current
                    and self.LEGACY_TASK_COMPAT_FIELD not in task):
                raise ValueError(
                    "current simulator task lifecycle compatibility is required"
                )
            legacy_task = task.get(self.LEGACY_TASK_COMPAT_FIELD, False)
            if not isinstance(legacy_task, bool):
                raise ValueError("simulator task lifecycle compatibility must be boolean")
            if task.get("request_id") != task_id:
                raise ValueError("simulator task key does not match request_id")
            state = task.get("state")
            if not isinstance(state, str) or state not in self.TASK_STATES:
                raise ValueError("simulator task has an unsupported state")
            legacy_terminal_record = (
                legacy_task
                and state in self.TERMINAL
                and "request_fingerprint" not in task
                and "semantic_fingerprint" not in task
                and "next_poll_at_epoch_ms" not in task
            )
            for field in ("poll_count", "retry_count"):
                value = task.get(field)
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ValueError(
                        f"simulator task {field} must be a non-negative integer"
                    )
            if task["retry_count"] > task["poll_count"]:
                raise ValueError("simulator task retry_count cannot exceed poll_count")
            if task["retry_count"] > self.max_retries and not legacy_terminal_record:
                raise ValueError("simulator task retry_count exceeds execution policy")
            if task["poll_count"] > self.timeout_polls + 1 and not legacy_terminal_record:
                raise ValueError("simulator task poll_count exceeds timeout policy")
            events = task.get("events")
            if (not isinstance(events, list)
                    or any(not isinstance(event, str) or not event for event in events)):
                raise ValueError("simulator task events must be a list of non-empty strings")
            # Earliest terminal snapshots did not always retain an artifact or
            # error.  They also predate request fingerprints, so that absence is
            # the only durable provenance available for this read-only legacy
            # exception.  New task records always include both fingerprints and
            # therefore cannot use a hand-added marker to bypass validation.
            artifact_ref = task.get("artifact_ref")
            if artifact_ref is not None:
                try:
                    artifact_sha256_from_ref(artifact_ref)
                except (TypeError, ValueError) as exc:
                    raise ValueError("simulator task artifact_ref is invalid") from exc
            if state != "succeeded" and artifact_ref is not None:
                raise ValueError("only a succeeded simulator task may retain an artifact_ref")
            if state == "succeeded" and artifact_ref is None and not legacy_terminal_record:
                raise ValueError("succeeded simulator task must retain an artifact_ref")
            submission_state = task.get("submission_state")
            if (not isinstance(submission_state, str)
                    or submission_state not in {"pending", "submitted"}):
                raise ValueError("simulator task has invalid submission_state")
            if (submission_state == "pending"
                    and state not in {"queued", "cancelled"}):
                raise ValueError("pending simulator submission has an invalid task state")
            if not isinstance(task.get("cancel_requested"), bool):
                raise ValueError("simulator task cancel_requested must be boolean")
            fingerprints = ("request_fingerprint", "semantic_fingerprint")
            present_fingerprints = [field for field in fingerprints if field in task]
            if present_fingerprints and len(present_fingerprints) != len(fingerprints):
                raise ValueError("simulator task request fingerprints are incomplete")
            if not legacy_task and len(present_fingerprints) != len(fingerprints):
                raise ValueError("current simulator task requires request fingerprints")
            if present_fingerprints and not events:
                raise ValueError("current simulator task events must not be empty")
            for field in present_fingerprints:
                self._validate_task_digest(task[field], field)
            if "idempotency_key_fingerprint" in task:
                key_fingerprint = task["idempotency_key_fingerprint"]
                if not present_fingerprints:
                    raise ValueError(
                        "simulator task idempotency key requires request fingerprints"
                    )
                if key_fingerprint is not None:
                    self._validate_task_digest(key_fingerprint, "idempotency_key_fingerprint")
            elif not legacy_task:
                raise ValueError(
                    "current simulator task requires idempotency_key_fingerprint"
                )
            # Current tasks are created with a durable due time as well as
            # request fingerprints.  For that format, retain the minimal
            # event facts that fence the external side-effect boundaries.  Do
            # not apply this grammar to predecessor snapshots: their event
            # list predates the durable submission/cancellation intent.
            current_task_events = not legacy_task
            if current_task_events:
                has_submission_intent = "submission_intent" in events
                has_submitted = "submitted" in events
                has_cancel_intent = "cancel_intent" in events
                if (submission_state == "pending"
                        and not has_submission_intent):
                    raise ValueError(
                        "pending simulator submission must retain submission_intent"
                    )
                if submission_state == "pending" and has_submitted:
                    raise ValueError(
                        "pending simulator submission cannot retain submitted event"
                    )
                if submission_state == "submitted" and not has_submitted:
                    raise ValueError(
                        "submitted simulator task must retain submitted event"
                    )
                if task["cancel_requested"] and not has_cancel_intent:
                    raise ValueError(
                        "cancel-requested simulator task must retain cancel_intent"
                    )
                if not task["cancel_requested"] and has_cancel_intent:
                    raise ValueError(
                        "simulator task cancel intent does not match cancel_requested"
                    )
                if (task["cancel_requested"] and state in self.TERMINAL
                        and state != "cancelled"):
                    raise ValueError(
                        "cancel-requested simulator task has an invalid terminal state"
                    )
                if state in self.TERMINAL and events[-1] != state:
                    raise ValueError(
                        "terminal simulator task event stream must end with its state"
                    )
            error = task.get("error")
            if state == "failed":
                if ((not isinstance(error, str) or not error)
                        and not legacy_terminal_record):
                    raise ValueError("failed simulator task must retain a non-empty error")
            elif error is not None:
                raise ValueError("only a failed simulator task may retain an error")

    @staticmethod
    def _canonical_sha256(value: Any) -> str:
        """Return a stable digest for JSON-safe data without retaining its contents."""
        try:
            canonical = json.dumps(
                value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ValueError("request must be canonically JSON serializable") from exc
        return hashlib.sha256(canonical).hexdigest()

    @staticmethod
    def _idempotency_key_fingerprint(idempotency_key: str | None) -> str | None:
        if idempotency_key is None:
            return None
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise ValueError("idempotency_key must be a non-empty string")
        return hashlib.sha256(b"idempotency-key/v1\0" + idempotency_key.encode("utf-8")).hexdigest()

    def _task_for_idempotency_key(self, key_fingerprint: str) -> dict[str, Any] | None:
        matches = [
            task for task in self.state["tasks"].values()
            if task.get("idempotency_key_fingerprint") == key_fingerprint
        ]
        if len(matches) > 1:
            raise ValueError("idempotency_key is ambiguously bound in persisted state")
        return matches[0] if matches else None

    def _dispatch_pending_task(self, task: dict[str, Any]) -> dict[str, Any]:
        """Reconcile one durable, simulator-local provider submission intent.

        ``FakeProvider.create`` is keyed by ``request_id`` and is idempotent.
        Replaying a pending intent is therefore safe in this contract-only
        simulator, including after a response is lost after provider accept.
        A production Rust capability must use the provider's verified
        idempotency/query semantics instead of inheriting this assumption.
        """

        with self._state_write_lock():
            return self._dispatch_pending_task_locked(task["request_id"])

    def _dispatch_pending_task_locked(self, request_id: str) -> dict[str, Any]:
        self._ensure_state_current_locked()
        self._validate_task_lifecycle()
        self._validate_scheduling_policy_state()
        self._validate_scheduling_state()
        task = self._task(request_id)
        if task["state"] in self.TERMINAL:
            return task
        submission_state = task.get("submission_state")
        if submission_state == "submitted":
            return task
        if submission_state != "pending":
            raise ValueError("simulator task has invalid submission_state")
        if task.get("cancel_requested"):
            raise RuntimeError("simulator task has a pending cancellation intent")
        started_ms = self._now_ms()
        # A create call is itself an external side-effect boundary.  Publish a
        # provisional due before crossing it so recovery has a best-effort
        # delay after a slow/ambiguous create. A production lease/outbox is
        # still required to cover an unbounded process-stop window.
        task["next_poll_at_epoch_ms"] = self._next_poll_at(started_ms)
        self._save_locked()
        try:
            self.provider.create(task["request_id"])
        except Exception:
            # Submission remains an unknown provider outcome. Keep the intent
            # pending, but give scheduler-driven reconciliation a fresh delay
            # after an ordinary local return. BaseException deliberately keeps
            # the pre-call snapshot for process-stop recovery tests.
            task["next_poll_at_epoch_ms"] = self._next_poll_at(
                self._schedule_now(started_ms)
            )
            self._save_locked()
            raise
        task["submission_state"] = "submitted"
        # The first provider poll remains immediately eligible after a
        # successful create; subsequent queued/running responses apply the
        # configured interval.  Anchor this to create completion so a slow
        # submission does not leave a stale past due in the snapshot.
        task["next_poll_at_epoch_ms"] = self._schedule_now(started_ms)
        task["events"].append("submitted")
        self._save_locked()
        return task

    def _validate_checkpoint_task_bindings(self, checkpoint: dict[str, Any]) -> None:
        """Fail closed if a durable receipt/profile names another task.

        The checkpoint carries only request hashes, while the local simulator
        owns the corresponding task records.  Checking the two sides prevents
        a hand-edited checkpoint from attaching an existing charged task to a
        different execution profile during recovery.
        """

        profiles_by_digest = {
            canonical_json_sha256(profile): profile
            for profile in checkpoint["execution_profiles"]
        }
        profiles_by_request = {
            profile["request_id"]: profile
            for profile in checkpoint["execution_profiles"]
        }
        matched_task_ids: set[str] = set()
        for request_id, profile in profiles_by_request.items():
            task = self.state["tasks"].get(request_id)
            if task is not None and task.get("request_fingerprint") != profile["request_sha256"]:
                raise ValueError("simulator task does not match checkpoint execution profile")
            if task is not None:
                matched_task_ids.add(request_id)
        current_request_id = checkpoint["current_request_id"]
        if current_request_id is not None and current_request_id not in profiles_by_request:
            raise ValueError("checkpoint current request has no local execution profile")
        for receipt in checkpoint["receipts"]:
            task_id = receipt["provider_task_id"]
            if task_id is None:
                continue
            task = self.state["tasks"].get(task_id)
            if task is None:
                raise ValueError("checkpoint receipt names an unknown simulator task")
            task_state = task.get("state")
            receipt_status = receipt["status"]
            if receipt_status == "succeeded":
                if task_state != "succeeded":
                    raise ValueError("checkpoint success receipt does not match simulator task state")
                outputs = receipt["output_artifacts"]
                artifact_ref = task.get("artifact_ref")
                if (not isinstance(artifact_ref, str) or not outputs
                        or outputs[0]["artifact_ref"] != artifact_ref):
                    raise ValueError("checkpoint success receipt does not match simulator task artifact")
            elif task_state != receipt_status:
                raise ValueError("checkpoint terminal receipt does not match simulator task state")
            profile_digest = receipt["execution_profile_sha256"]
            if profile_digest is not None:
                profile = profiles_by_digest.get(profile_digest)
                if profile is None or task.get("request_fingerprint") != profile["request_sha256"]:
                    raise ValueError("checkpoint receipt task does not match its execution profile")
            matched_task_ids.add(task_id)
        if checkpoint["submitted"] and not matched_task_ids:
            raise ValueError("submitted checkpoint has no matching simulator task")
        if checkpoint["state"] != "running":
            receipts_by_stage = {
                receipt["stage"]: receipt
                for receipt in checkpoint["receipts"]
                if receipt["stage"] in {"coarse_generation", "fine_generation"}
            }
            for profile in checkpoint["execution_profiles"]:
                task = self.state["tasks"].get(profile["request_id"])
                if task is None:
                    continue
                if task.get("state") not in self.TERMINAL:
                    raise ValueError("terminal checkpoint retains a non-terminal simulator task")
                receipt = receipts_by_stage.get(profile["stage"])
                if receipt is None or receipt["provider_task_id"] != profile["request_id"]:
                    raise ValueError(
                        "terminal checkpoint profile task is not bound to its generation receipt"
                    )

    def _validate_active_request_ownership(self, checkpoint: dict[str, Any]) -> None:
        """Prevent two resumable runs from sharing one provider request.

        A request ID is the simulator's idempotency/charging unit.  If two
        active checkpoints could claim it, cancelling or resuming one run
        would mutate the other run's task.  Completed history is deliberately
        excluded: terminal manifests may retain the same request lineage.
        """

        if checkpoint["state"] != "running":
            return
        run_id = checkpoint["run_id"]
        request_ids = {profile["request_id"] for profile in checkpoint["execution_profiles"]}
        for other_run_id, raw_other in self.state["runs"].items():
            if other_run_id == run_id:
                continue
            other = validate_run_checkpoint(raw_other)
            if other["state"] != "running":
                continue
            overlap = request_ids & {
                profile["request_id"] for profile in other["execution_profiles"]
            }
            if overlap:
                shared = ", ".join(sorted(overlap))
                raise ValueError(
                    f"request_id is already owned by active simulated run: {shared}"
                )

    def _load(self) -> dict[str, Any]:
        if not self.state_path.exists():
            self._state_fingerprint = None
            return {"tasks": {}, "reserved_fen": 0, "spent_fen": 0,
                    "runs": {}, "completed_runs": {}}
        encoded = self.state_path.read_bytes()
        self._state_fingerprint = hashlib.sha256(encoded).hexdigest()
        state = json.loads(encoded.decode("utf-8"))
        if not isinstance(state, dict):
            raise ValueError("simulator state must be an object")
        return state

    def _normalize_state(self) -> bool:
        """Add journal containers while preserving legacy task-only state."""

        changed = False
        defaults = {"tasks": {}, "reserved_fen": 0, "spent_fen": 0,
                    "runs": {}, "completed_runs": {}}
        for field, default in defaults.items():
            if field not in self.state:
                self.state[field] = deepcopy(default)
                changed = True
        if (not isinstance(self.state["tasks"], dict)
                or not isinstance(self.state["runs"], dict)
                or not isinstance(self.state["completed_runs"], dict)
                or isinstance(self.state["reserved_fen"], bool)
                or not isinstance(self.state["reserved_fen"], int)
                or self.state["reserved_fen"] < 0
                or isinstance(self.state["spent_fen"], bool)
                or not isinstance(self.state["spent_fen"], int)
                or self.state["spent_fen"] < 0):
            raise ValueError("simulator state has invalid top-level fields")
        return changed

    def _read_state_format(self) -> bool:
        """Return whether a snapshot already declares the current local format.

        An absent marker is the only supported compatibility path for snapshots
        written before lifecycle validation existed.  A present but different
        marker is not guessed or downgraded.
        """

        if self.STATE_FORMAT_FIELD not in self.state:
            return False
        if self.state[self.STATE_FORMAT_FIELD] != self.STATE_FORMAT:
            raise ValueError("simulator state has an unsupported format")
        return True

    def _mark_state_format(self) -> bool:
        """Persist the current format marker after a successful legacy migration."""

        if self._state_format_current:
            return False
        self.state[self.STATE_FORMAT_FIELD] = self.STATE_FORMAT
        self._state_format_current = True
        return True

    def _validate_state_format(self) -> None:
        if self.state.get(self.STATE_FORMAT_FIELD) != self.STATE_FORMAT:
            raise ValueError("simulator state format changed after recovery")

    def _validate_current_state_policy_fields(self) -> None:
        if ("execution_policy" not in self.state
                or "scheduling_policy" not in self.state):
            raise ValueError(
                "current simulator state requires execution_policy and scheduling_policy"
            )

    def _migrate_legacy_task_lifecycle_fields(self) -> bool:
        """Migrate fields that older task snapshots could safely omit.

        The original simulator persisted a task only after ``create`` returned,
        so an old task is known to have a dispatched submission and no
        cancellation intent.  Those two facts are the only lifecycle facts we
        can infer without replaying a provider call.  Each migrated task keeps
        an explicit compatibility marker; new tasks are never allowed to use
        this path merely because some of their fields were deleted.
        """

        changed = False
        # The due-time scheduler is the last predecessor format before this
        # explicit marker.  Unversioned snapshots without it keep compatibility
        # task markers; scheduler-aware snapshots are validated as current.
        legacy_snapshot = (
            not self._state_format_current
            and "scheduling_policy" not in self.state
        )
        for task_id, task in self.state["tasks"].items():
            if not isinstance(task_id, str) or not task_id:
                raise ValueError("simulator task key must be a non-empty string")
            if not isinstance(task, dict):
                raise ValueError("simulator task must be an object")
            if self._state_format_current:
                legacy_task = task.get(self.LEGACY_TASK_COMPAT_FIELD)
                if not isinstance(legacy_task, bool):
                    raise ValueError(
                        "current simulator task lifecycle compatibility is required"
                    )
            else:
                if self.LEGACY_TASK_COMPAT_FIELD in task:
                    raise ValueError(
                        "unversioned simulator task cannot declare lifecycle compatibility"
                    )
                legacy_task = legacy_snapshot
                task[self.LEGACY_TASK_COMPAT_FIELD] = legacy_task
                changed = True
            # The key is the only durable ownership identifier.  Never infer a
            # missing request_id from it: a truncated or hand-edited record must
            # stop before any provider I/O.
            if task.get("request_id") != task_id:
                raise ValueError("simulator task key does not match request_id")
            state = task.get("state")
            if (not isinstance(state, str)
                    or (state not in self.TASK_STATES
                        and not (legacy_task and not self._state_format_current
                                 and state == "timed_out"))):
                raise ValueError("simulator task has an unsupported state")
            # Historical task-only snapshots did not always carry these
            # counters/journal fields.  Their absence is safe to represent as
            # an untouched task (zero attempts, no observed events), but an
            # explicitly present malformed value is never repaired.  Once the
            # state format marker is present, only explicitly marked historical
            # tasks retain this compatibility path.
            if legacy_task:
                for field in ("poll_count", "retry_count"):
                    if field not in task:
                        task[field] = 0
                        changed = True
                if "events" not in task:
                    task["events"] = []
                    changed = True
                if "artifact_ref" not in task:
                    task["artifact_ref"] = None
                    changed = True
            if "poll_count" in task:
                value = task["poll_count"]
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ValueError(
                        "simulator task poll_count must be a non-negative integer"
                    )
            if "retry_count" in task:
                value = task["retry_count"]
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ValueError(
                        "simulator task retry_count must be a non-negative integer"
                    )
            if "events" in task and not isinstance(task["events"], list):
                raise ValueError("simulator task events must be a list")
            if "artifact_ref" not in task:
                raise ValueError("simulator task artifact_ref is required")

            # ``submission_state`` and ``cancel_requested`` were introduced by
            # the durable outbox/cancellation work.  Only explicitly marked
            # historical tasks may receive their compatibility defaults.
            if "submission_state" not in task:
                if not legacy_task:
                    raise ValueError("simulator task submission_state is required")
                task["submission_state"] = "submitted"
                changed = True
            if "cancel_requested" not in task:
                if not legacy_task:
                    raise ValueError("simulator task cancel_requested is required")
                task["cancel_requested"] = False
                changed = True

        return changed

    def _migrate_legacy_submission_states(self) -> bool:
        """Mark old persisted tasks as already dispatched.

        Older simulator versions only persisted a task after ``create``
        returned, so every legacy on-disk task already crossed that boundary.
        Treating it as pending on upgrade could unnecessarily replay a legacy
        provider call; the new pending state is reserved for durable intents.
        """

        changed = False
        for task in self.state["tasks"].values():
            if not isinstance(task, dict):
                raise ValueError("simulator task must be an object")
            if "submission_state" not in task:
                task["submission_state"] = "submitted"
                changed = True
            elif (not isinstance(task["submission_state"], str)
                    or task["submission_state"] not in {"pending", "submitted"}):
                raise ValueError("simulator task has invalid submission_state")
            if "cancel_requested" not in task:
                task["cancel_requested"] = False
                changed = True
            elif not isinstance(task["cancel_requested"], bool):
                raise ValueError("simulator task cancel_requested must be boolean")
        return changed

    def _migrate_legacy_schedule_fields(self, *, allow_legacy_live_fields: bool) -> bool:
        """Give old live tasks an immediately-due scheduler field.

        A missing timestamp on a live legacy task is safe to interpret as
        ``0``: it preserves the former immediate-poll behavior. Terminal old
        records may omit the field because they can never be polled again.
        Once a snapshot declares a scheduling policy, however, a live task
        without its due time could be a partial write or tampering; reject it
        instead of silently scheduling work immediately.
        """

        changed = False
        field = "next_poll_at_epoch_ms"
        for task in self.state["tasks"].values():
            if not isinstance(task, dict):
                raise ValueError("simulator task must be an object")
            if task.get("state") in self.TERMINAL:
                if field in task:
                    self._validate_poll_timestamp(task[field], terminal=True)
                elif not task.get(self.LEGACY_TASK_COMPAT_FIELD, False):
                    raise ValueError(
                        "simulator terminal task next_poll_at_epoch_ms is required"
                    )
                continue
            if field not in task:
                if not allow_legacy_live_fields:
                    raise ValueError(
                        "simulator live task next_poll_at_epoch_ms is required"
                    )
                task[field] = 0
                changed = True
            else:
                self._validate_poll_timestamp(task[field], terminal=False)
        return changed

    @staticmethod
    def _validate_poll_timestamp(value: Any, *, terminal: bool) -> None:
        if terminal:
            if value is not None:
                raise ValueError(
                    "simulator terminal task next_poll_at_epoch_ms must be null"
                )
            return
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(
                "simulator live task next_poll_at_epoch_ms must be a non-negative integer"
            )

    def _validate_scheduling_state(self) -> None:
        """Validate durable task timestamps before reads, I/O, or writes."""

        field = "next_poll_at_epoch_ms"
        for task in self.state["tasks"].values():
            if not isinstance(task, dict):
                raise ValueError("simulator task must be an object")
            terminal = task.get("state") in self.TERMINAL
            if field not in task:
                if (terminal
                        and task.get(self.LEGACY_TASK_COMPAT_FIELD, False)):
                    continue
                if terminal:
                    raise ValueError(
                        "simulator terminal task next_poll_at_epoch_ms is required"
                    )
                raise ValueError(
                    "simulator live task next_poll_at_epoch_ms is required"
                )
            self._validate_poll_timestamp(task[field], terminal=terminal)

    def _migrate_legacy_timeout_tasks(self) -> bool:
        """Normalize pre-v1-compatible ``timed_out`` records during recovery."""
        changed = False
        for task in self.state.get("tasks", {}).values():
            if not isinstance(task, dict):
                raise ValueError("simulator task must be an object")
            if task.get("state") != "timed_out":
                continue
            # ``timed_out`` predates the durable execution and scheduling
            # policies.  Once either policy exists, accepting this retired
            # token would silently repair a current-format partial write (or
            # tampering) instead of rejecting it before state publication.
            if ("execution_policy" in self.state
                    or "scheduling_policy" in self.state):
                raise ValueError("simulator task has an unsupported state")
            reservation = task.get("reserved_fen", 0)
            reserved_total = self.state.get("reserved_fen", 0)
            if (isinstance(reservation, bool) or not isinstance(reservation, int)
                    or reservation < 0 or isinstance(reserved_total, bool)
                    or not isinstance(reserved_total, int) or reserved_total < reservation):
                raise ValueError("legacy timeout budget state is inconsistent")
            self.state["reserved_fen"] = reserved_total - reservation
            task["reserved_fen"] = 0
            task["state"] = "failed"
            task["error"] = "timeout"
            events = task.setdefault("events", [])
            # Do not leak the retired terminal token through the recovered
            # event stream; retain the cause as its own stable event instead.
            task["events"] = [event for event in events if event != "timed_out"]
            events = task["events"]
            if "error:timeout" not in events:
                events.append("error:timeout")
            if not events or events[-1] != "failed":
                events.append("failed")
            changed = True
        return changed

    def _save(self) -> None:
        """Publish state with a local single-writer fence and atomic replace.

        The fingerprint is an optimistic version check for independently
        constructed simulator instances.  The OS lock makes the compare and
        replace one local critical section; a stale writer reloads current
        state and fails before it can cross a provider boundary.
        """

        with self._state_write_lock():
            self._save_locked()

    def _save_locked(self) -> None:
        """Publish state while the caller owns ``_state_write_lock``."""

        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        expected_fingerprint = self._state_fingerprint
        current_fingerprint = self._state_file_fingerprint()
        if current_fingerprint != expected_fingerprint:
            self.state = self._load()
            raise ConcurrentStateUpdateError(
                "simulator state changed; recreate or retry from the current state"
            )
        self._validate_task_lifecycle()
        self._validate_scheduling_policy_state()
        self._validate_state_budget_totals()
        self._validate_scheduling_state()
        encoded = json.dumps(self.state, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self._write_state_atomically(encoded)
        self._state_fingerprint = hashlib.sha256(encoded).hexdigest()

    def _ensure_state_current(self) -> None:
        """Reject a stale snapshot before a caller can reach provider I/O."""

        with self._state_write_lock():
            self._ensure_state_current_locked()

    def _ensure_state_current_locked(self) -> None:
        """Reject a stale snapshot while the caller owns ``_state_write_lock``."""

        if self._state_file_fingerprint() == self._state_fingerprint:
            return
        self.state = self._load()
        raise ConcurrentStateUpdateError(
            "simulator state changed; recreate or retry from the current state"
        )

    def _state_file_fingerprint(self) -> str | None:
        if not self.state_path.exists():
            return None
        return hashlib.sha256(self.state_path.read_bytes()).hexdigest()

    def _write_state_atomically(self, encoded: bytes) -> None:
        descriptor, temporary_name = tempfile.mkstemp(
            dir=self.state_path.parent, prefix=f".{self.state_path.name}.", suffix=".tmp",
        )
        temporary: Path | None = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as file:
                file.write(encoded)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.state_path)
            temporary = None
            self._fsync_state_directory()
        finally:
            if temporary is not None:
                try:
                    temporary.unlink()
                except FileNotFoundError:
                    pass

    def _fsync_state_directory(self) -> None:
        """Persist the replacement directory entry where the platform allows it."""

        if os.name == "nt":
            return
        try:
            descriptor = os.open(self.state_path.parent, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(descriptor)
        except OSError:
            pass
        finally:
            os.close(descriptor)

    @contextmanager
    def _state_write_lock(self) -> Iterator[None]:
        """Serialise cooperative writers across threads and local processes."""

        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        key = str(self.state_path.absolute())
        with _STATE_THREAD_LOCKS_GUARD:
            thread_lock = _STATE_THREAD_LOCKS.setdefault(key, threading.RLock())
        with thread_lock:
            lock_path = self.state_path.with_name(f".{self.state_path.name}.lock")
            descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            locked = False
            try:
                if os.name == "nt":
                    import msvcrt

                    if os.fstat(descriptor).st_size == 0:
                        os.write(descriptor, b"0")
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
                else:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_EX)
                locked = True
                yield
            finally:
                if locked:
                    if os.name == "nt":
                        import msvcrt

                        os.lseek(descriptor, 0, os.SEEK_SET)
                        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(descriptor, fcntl.LOCK_UN)
                os.close(descriptor)


def _prepare_pipeline_requests(
    pipeline: dict[str, Any], runtime_capabilities: Any,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    """Validate the whole pipeline and bind every v2 plan before submit.

    Request-level Rust validation alone is insufficient here: the crop,
    supplement, quality, and fine-request links can otherwise be modified
    after planning and only fail after a coarse provider task has consumed
    budget.  The pure semantic validator runs before this function returns a
    request that a caller can submit.
    """

    if isinstance(runtime_capabilities, (str, bytes)):
        raise ValueError("runtime_capabilities must be an iterable of strings")
    try:
        # A generator must be materialized once: both coarse and fine
        # preparation consume the capability set.
        runtime_capabilities = tuple(runtime_capabilities)
    except TypeError as exc:
        raise ValueError("runtime_capabilities must be an iterable of strings") from exc
    pipeline = validate_video_pipeline(pipeline)
    schema = pipeline.get("schema")
    stages = pipeline["stages"]
    coarse = stages[0].get("request")
    if schema == "video-generation-pipeline/v1":
        if any(name in coarse for name in ("scene_control_bundle", "action_control_bundle")):
            raise ValueError("embedded controls require video-generation-pipeline/v2")
        legacy_fine = pipeline.get("fine_request")
        if isinstance(legacy_fine, dict) and isinstance(legacy_fine.get("request"), dict):
            if any(name in legacy_fine["request"] for name in ("scene_control_bundle", "action_control_bundle")):
                raise ValueError("embedded controls require video-generation-pipeline/v2")
    plans = validate_pipeline_control_plans(pipeline) if schema == "video-generation-pipeline/v2" else {}

    prepared_coarse = prepare_rust_execution(
        coarse, runtime_capabilities,
        control_plan=plans.get("coarse_generation"),
    )
    fine = pipeline.get("fine_request")
    prepared_fine = None
    if fine is not None:
        if not isinstance(fine, dict) or not isinstance(fine.get("request"), dict):
            raise ValueError("pipeline fine generation request is invalid")
        prepared_fine = prepare_rust_execution(
            fine["request"], runtime_capabilities,
            control_plan=plans.get("fine_generation"),
        )
    if prepared_coarse["state"] == "blocked":
        return coarse, prepared_coarse, prepared_fine
    if prepared_fine is not None and prepared_fine["state"] == "blocked":
        return coarse, prepared_coarse, prepared_fine
    return prepared_coarse["request"], prepared_coarse, prepared_fine


def run_simulated_pipeline(
    pipeline: dict[str, Any], capability: TrustedCapabilitySimulator, *,
    runtime_capabilities: Any = (),
) -> dict[str, Any]:
    """Run coarse/fine work after Rust-wire and control-plan preparation.

    The default capability set intentionally has no control-plan support.  A
    test may pass ``("video-generation-control-plan/v1",)`` to model a
    negotiated runtime; that token is simulation input, not deployment proof.
    """

    # Keep the checked, deep-copied representation for the remainder of this
    # synchronous execution too.  Otherwise another holder of the caller's
    # mutable dictionary could alter a downstream stage after request-level
    # preparation but before this function reaches it.
    pipeline = validate_video_pipeline(pipeline)
    coarse, coarse_preparation, fine_preparation = _prepare_pipeline_requests(
        pipeline, runtime_capabilities,
    )
    if coarse_preparation["state"] == "blocked":
        return {
            "state": "blocked",
            "reason": coarse_preparation["reason"],
            "preparation": coarse_preparation,
            "submitted": False,
        }
    if fine_preparation is not None and fine_preparation["state"] == "blocked":
        return {
            "state": "blocked",
            "reason": fine_preparation["reason"],
            "preparation": fine_preparation,
            "submitted": False,
        }

    simulated_controls = (
        coarse_preparation["control_plan"] is not None
        or (fine_preparation is not None and fine_preparation["control_plan"] is not None)
    )

    capability.submit(coarse)
    task = capability.poll(coarse["request_id"])
    while task["state"] not in capability.TERMINAL:
        task = capability.poll(coarse["request_id"])
    if task["state"] != "succeeded":
        return {"state": task["state"], "coarse": task}
    content = capability.store.get(task["artifact_ref"])
    crop, supplement = pipeline["stages"][1:3]
    edited = SimulatedMediaProcessor.crop(content, crop["start_seconds"], crop["end_seconds"])
    edited = SimulatedMediaProcessor.supplement(edited, supplement["segments"])
    edited_ref = capability.store.put(SimulatedMediaProcessor.concatenate([edited]))
    fine = pipeline["fine_request"]
    if fine is None:
        result = {"state": "quality_rejected", "coarse": task, "edited_artifact_ref": edited_ref}
        if simulated_controls:
            result["control_enforcement"] = "simulated_contract_only"
        return result
    fine_request = fine_preparation["request"] if fine_preparation is not None else fine["request"]
    capability.submit(fine_request)
    fine_task = capability.poll(fine_request["request_id"])
    while fine_task["state"] not in capability.TERMINAL:
        fine_task = capability.poll(fine_request["request_id"])
    result = {"state": fine_task["state"], "coarse": task, "edited_artifact_ref": edited_ref,
              "fine": fine_task}
    if simulated_controls:
        result["control_enforcement"] = "simulated_contract_only"
    return result


def _poll_to_terminal(capability: TrustedCapabilitySimulator, request_id: str) -> dict[str, Any]:
    """Poll one simulator task through its durable terminal state."""

    task = capability.poll(request_id)
    while task["state"] not in capability.TERMINAL:
        task = capability.poll(request_id)
    return task


def _receipt_id(run_id: str, stage: str) -> str:
    # Keep IDs deterministic within one run while remaining safe for the
    # portable receipt contract.  The run itself is still explicitly chosen by
    # the caller, so a replay can preserve the same lineage identifiers.
    return f"{run_id}_{stage}"


def run_simulated_artifact_pipeline(
    pipeline: dict[str, Any], capability: TrustedCapabilitySimulator, *,
    runtime_capabilities: Any = (), run_id: str | None = None,
    source_image_mime_type: str = "image/png", evaluator_id: str = "simulated-quality",
    evaluator_version: str = "video-quality/v1",
) -> dict[str, Any]:
    """Run an artifact pipeline with durable simulator-only checkpoints.

    Intermediate state is stored with the simulator tasks and budget state.
    A process may stop after a provider submit, artifact write, or poll and
    resume the exact stage without submitting another request.  This remains
    a local contract simulation, not evidence of a real provider or Rust run.
    """

    if not isinstance(run_id, str) or not run_id.strip():
        run_id = f"run_{uuid4().hex}"
    if not isinstance(source_image_mime_type, str):
        raise ValueError("source_image_mime_type must be a supported MIME type")
    if isinstance(runtime_capabilities, (str, bytes)):
        raise ValueError("runtime_capabilities must be an iterable of strings")
    try:
        capabilities = tuple(runtime_capabilities)
    except TypeError as exc:
        raise ValueError("runtime_capabilities must be an iterable of strings") from exc

    # A terminal manifest is an immutable, self-validating record.  Reading it
    # must not depend on a currently negotiated execution capability: that
    # capability guarded the historical submit, while this path performs no
    # provider, artifact-store, or checkpoint side effect.  Keep the supplied
    # pipeline hash-bound and validate the full lineage before returning it.
    if not isinstance(pipeline, dict):
        raise ValueError("pipeline must be an object")
    pipeline_sha256 = canonical_json_sha256(pipeline)

    def result_for_run(
        run: dict[str, Any], submitted: bool, *, controls_simulated: bool,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "state": run["state"], "run": run, "receipts": run["receipts"],
            "submitted": submitted,
        }
        if controls_simulated:
            result["control_enforcement"] = "simulated_contract_only"
        return result

    completed_record = capability.get_completed_video_run_record(run_id)
    if completed_record is not None:
        completed_run = completed_record["run"]
        if completed_run["pipeline_sha256"] != pipeline_sha256:
            raise ValueError("run_id is already bound to a different pipeline")
        completed_run = validate_video_run(completed_run, pipeline=pipeline)
        return result_for_run(
            completed_run, completed_record["submitted"],
            # v2 plans have validated companion controls at historical submit
            # time.  Replaying a terminal manifest must retain that provenance
            # marker without re-negotiating a live control-plan capability.
            controls_simulated=pipeline.get("schema") == "video-generation-pipeline/v2",
        )

    # Validate every stage/link before either checkpoint or provider-related
    # side effect.  This makes a hand-edited malformed active/new pipeline
    # reject with zero simulator task/budget writes rather than failing after
    # coarse work. Terminal replay deliberately checks its immutable pipeline
    # hash first, above, so callers retain the established conflict diagnostic.
    pipeline = validate_video_pipeline(pipeline)

    coarse, coarse_preparation, fine_preparation = _prepare_pipeline_requests(
        pipeline, capabilities,
    )
    if coarse_preparation["state"] == "blocked":
        return {
            "state": "blocked", "reason": coarse_preparation["reason"],
            "preparation": coarse_preparation, "submitted": False,
        }
    if fine_preparation is not None and fine_preparation["state"] == "blocked":
        return {
            "state": "blocked", "reason": fine_preparation["reason"],
            "preparation": fine_preparation, "submitted": False,
        }
    if "video-execution-profile/v1" not in set(capabilities):
        return {
            "state": "blocked",
            "reason": "runtime_does_not_support_execution_profiles",
            "required_capability": "video-execution-profile/v1",
            "submitted": False,
        }

    stages = pipeline.get("stages")
    if not isinstance(stages, list) or len(stages) != 4:
        raise ValueError("pipeline must contain four ordered stages")
    coarse_stage, crop_stage, supplement_stage, quality_stage = stages
    source_image = build_artifact_descriptor(
        coarse.get("image_artifact_ref"), source_image_mime_type,
    )
    controls_simulated = (
        coarse_preparation["control_plan"] is not None
        or (fine_preparation is not None and fine_preparation["control_plan"] is not None)
    )

    expected_coarse_profile = build_video_execution_profile(
        coarse, stage="coarse_generation", profile_id=f"{run_id}_coarse",
        input_artifacts={"source_image": source_image},
        route={"provider": coarse_stage["provider"], "model": coarse_stage["model"]},
    )
    checkpoint = capability.get_run_checkpoint(run_id)
    if checkpoint is not None:
        if checkpoint["pipeline_sha256"] != pipeline_sha256:
            raise ValueError("run_id is already bound to a different pipeline")
        profiles = checkpoint["execution_profiles"]
        if (not profiles
                or canonical_json_sha256(profiles[0])
                != canonical_json_sha256(expected_coarse_profile)):
            raise ValueError("checkpoint coarse profile does not match the pipeline")
    else:
        # The first submit may only be reached after its content-addressed
        # source is verified. A resumed run trusts its persisted receipt chain.
        capability.store.get(source_image["artifact_ref"])
        checkpoint = build_run_checkpoint(
            run_id=run_id, pipeline_sha256=pipeline_sha256, state="running",
            next_stage="coarse_generation", current_request_id=coarse["request_id"],
            execution_profiles=[expected_coarse_profile], receipts=[],
            quality_evidence=None, latest_artifact=None, cancel_requested=False,
            submitted=False, revision=1,
        )
        checkpoint = capability.save_run_checkpoint(checkpoint)

    def persist(**changes: Any) -> dict[str, Any]:
        nonlocal checkpoint
        candidate = deepcopy(checkpoint)
        candidate.update(deepcopy(changes))
        candidate["revision"] = checkpoint["revision"] + 1
        checkpoint = capability.save_run_checkpoint(candidate)
        return checkpoint

    sentinel = object()

    def parent_digest() -> str | None:
        receipts = checkpoint["receipts"]
        return stage_receipt_sha256(receipts[-1]) if receipts else None

    def stage_input(stage: str) -> dict[str, str]:
        receipts = checkpoint["receipts"]
        if stage == "coarse_generation":
            return source_image
        if not receipts:
            raise ValueError("stage input is unavailable before the first receipt")
        previous = receipts[-1]
        if stage == "fine_generation":
            return previous["input_artifacts"][0]
        return previous["output_artifacts"][0]

    def record(
        receipt: dict[str, Any], *, terminal_state: str | None = None,
        quality_evidence: Any = sentinel, latest_artifact: Any = sentinel,
    ) -> None:
        receipts = checkpoint["receipts"] + [receipt]
        next_stage = None if terminal_state is not None else RUN_STAGES[len(receipts)]
        persist(
            state=terminal_state or "running", next_stage=next_stage,
            current_request_id=None, receipts=receipts,
            quality_evidence=(
                checkpoint["quality_evidence"]
                if quality_evidence is sentinel else quality_evidence
            ),
            latest_artifact=(
                checkpoint["latest_artifact"]
                if latest_artifact is sentinel else latest_artifact
            ),
        )

    def finish_terminal() -> dict[str, Any]:
        run = build_video_run(
            run_id=run_id, pipeline=pipeline, state=checkpoint["state"],
            execution_profiles=checkpoint["execution_profiles"],
            receipts=checkpoint["receipts"],
            quality_evidence=checkpoint["quality_evidence"],
            latest_artifact=checkpoint["latest_artifact"],
        )
        stored = capability.complete_video_run(
            run, pipeline=pipeline, submitted=checkpoint["submitted"],
        )
        return result_for_run(
            stored, checkpoint["submitted"], controls_simulated=controls_simulated,
        )

    def cancel_current_stage() -> dict[str, Any] | None:
        stage = checkpoint["next_stage"]
        if stage is None:
            raise ValueError("running checkpoint has no stage to cancel")
        input_artifact = stage_input(stage)
        provider_task_id = None
        task_state = "cancelled"
        task_error = "run_cancelled"
        task_artifact: dict[str, str] | None = None
        if stage in {"coarse_generation", "fine_generation"}:
            request_id = checkpoint["current_request_id"]
            if request_id is not None:
                # Check local ownership before invoking the provider.  A
                # provider-side KeyError (or any other transport failure) is
                # not evidence that the local task is absent and must remain
                # observable to the caller with the cancel intent durable.
                task = capability.state["tasks"].get(request_id)
                if task is not None:
                    if not checkpoint["submitted"]:
                        persist(submitted=True)
                    provider_task_id = task.get("request_id") or request_id
                    if task.get("state") not in capability.TERMINAL:
                        task = capability.cancel(request_id)
                    task_state = task.get("state")
                    if task_state not in capability.TERMINAL:
                        raise ValueError("simulator cancel returned a non-terminal task")
                    task_error = str(
                        task.get("error")
                        or ("run_cancelled" if task_state == "cancelled" else task_state)
                    )
                    if task_state == "succeeded":
                        artifact_ref = task.get("artifact_ref")
                        if not isinstance(artifact_ref, str):
                            raise ValueError("succeeded simulator task has no artifact")
                        task_artifact = build_artifact_descriptor(artifact_ref, "video/mp4")
                        capability.store.get(task_artifact["artifact_ref"])
        profile_digest = None
        for profile in checkpoint["execution_profiles"]:
            if profile["stage"] == stage:
                profile_digest = canonical_json_sha256(profile)
                break
        if task_state == "succeeded":
            assert task_artifact is not None
            receipt = build_stage_receipt(
                receipt_id=_receipt_id(run_id, stage), run_id=run_id, stage=stage,
                attempt=1, status="succeeded", parent_receipt_sha256=parent_digest(),
                input_artifacts=[input_artifact], output_artifacts=[task_artifact],
                execution_profile_sha256=profile_digest,
                quality_evidence_sha256_value=None, provider_task_id=provider_task_id,
                error=None, simulated=True,
            )
            if stage == "fine_generation":
                record(
                    receipt, terminal_state="succeeded", latest_artifact=task_artifact,
                )
                return finish_terminal()
            # The succeeded provider task wins this stage's cancellation race.
            # Keep the durable cancel intent so the next stage is cancelled on
            # the same pass through the state machine.
            record(receipt)
            return None

        terminal_state = "cancelled" if task_state == "cancelled" else "failed"
        receipt = build_stage_receipt(
            receipt_id=_receipt_id(run_id, stage), run_id=run_id, stage=stage,
            attempt=1, status=terminal_state, parent_receipt_sha256=parent_digest(),
            input_artifacts=[input_artifact], output_artifacts=[],
            execution_profile_sha256=profile_digest,
            quality_evidence_sha256_value=None, provider_task_id=provider_task_id,
            error=task_error, simulated=True,
        )
        record(receipt, terminal_state=terminal_state)
        return finish_terminal()

    def failure_receipt(
        stage: str, input_artifact: dict[str, str], error: str,
        profile: dict[str, Any] | None = None, provider_task_id: str | None = None,
        state: str = "failed",
    ) -> dict[str, Any]:
        return build_stage_receipt(
            receipt_id=_receipt_id(run_id, stage), run_id=run_id, stage=stage,
            attempt=1, status=state, parent_receipt_sha256=parent_digest(),
            input_artifacts=[input_artifact], output_artifacts=[],
            execution_profile_sha256=(
                canonical_json_sha256(profile) if profile is not None else None
            ),
            quality_evidence_sha256_value=None, provider_task_id=provider_task_id,
            error=error, simulated=True,
        )

    def run_generation(
        stage: str, request: dict[str, Any], profile: dict[str, Any],
    ) -> dict[str, Any] | None:
        if checkpoint["current_request_id"] != request["request_id"]:
            if checkpoint["current_request_id"] is not None:
                raise ValueError("checkpoint current request does not match the pipeline request")
            persist(current_request_id=request["request_id"])
        if checkpoint["cancel_requested"]:
            return cancel_current_stage()
        error_prefix = "coarse" if stage == "coarse_generation" else "fine"
        try:
            capability.submit(request)
        except Exception as exc:
            # ``submit`` persists its task reservation before returning.  A
            # transport-style exception can therefore happen after a durable
            # task exists (the local equivalent of an ambiguous provider
            # submit).  Closing the run here would strand that task and its
            # reserved budget because a later call would only return the
            # terminal run.  Keep the checkpoint resumable instead; the next
            # invocation retries the same request ID idempotently.
            if request["request_id"] in capability.state["tasks"]:
                if not checkpoint["submitted"]:
                    persist(submitted=True)
                raise
            receipt = failure_receipt(
                stage, stage_input(stage),
                f"{error_prefix}_execution:{exc.__class__.__name__}", profile,
            )
            record(receipt, terminal_state="failed")
            return finish_terminal()
        if not checkpoint["submitted"]:
            persist(submitted=True)
        # A poll exception is an unknown-outcome boundary: the task may still
        # be running, may already have emitted an artifact, or may become
        # terminal after the exception.  The current request ID and submitted
        # flag are already durable, so propagate the exception and let a later
        # invocation resume it rather than writing a false terminal receipt.
        task = _poll_to_terminal(capability, request["request_id"])
        if task["state"] != "succeeded":
            terminal_state = "cancelled" if task["state"] == "cancelled" else "failed"
            receipt = failure_receipt(
                stage, stage_input(stage),
                str(task.get("error") or task["state"]), profile,
                provider_task_id=task.get("request_id"), state=terminal_state,
            )
            record(receipt, terminal_state=terminal_state)
            return finish_terminal()
        artifact = build_artifact_descriptor(task["artifact_ref"], "video/mp4")
        capability.store.get(artifact["artifact_ref"])
        receipt = build_stage_receipt(
            receipt_id=_receipt_id(run_id, stage), run_id=run_id, stage=stage,
            attempt=1, status="succeeded", parent_receipt_sha256=parent_digest(),
            input_artifacts=[stage_input(stage)], output_artifacts=[artifact],
            execution_profile_sha256=canonical_json_sha256(profile),
            quality_evidence_sha256_value=None, provider_task_id=task.get("request_id"),
            error=None, simulated=True,
        )
        terminal_state = "succeeded" if stage == "fine_generation" else None
        record(
            receipt, terminal_state=terminal_state,
            latest_artifact=artifact if terminal_state is not None else sentinel,
        )
        return finish_terminal() if terminal_state is not None else None

    while checkpoint["state"] == "running":
        stage = checkpoint["next_stage"]
        if stage == "coarse_generation":
            result = run_generation(
                "coarse_generation", coarse, checkpoint["execution_profiles"][0],
            )
            if result is not None:
                return result
        elif stage == "crop":
            if checkpoint["cancel_requested"]:
                result = cancel_current_stage()
                if result is not None:
                    return result
                continue
            input_artifact = stage_input("crop")
            try:
                content = capability.store.get(input_artifact["artifact_ref"])
                cropped = SimulatedMediaProcessor.crop(
                    content, crop_stage["start_seconds"], crop_stage["end_seconds"],
                )
                output_artifact = build_artifact_descriptor(
                    capability.store.put(cropped), "video/mp4",
                )
                receipt = build_stage_receipt(
                    receipt_id=_receipt_id(run_id, "crop"), run_id=run_id, stage="crop",
                    attempt=1, status="succeeded", parent_receipt_sha256=parent_digest(),
                    input_artifacts=[input_artifact], output_artifacts=[output_artifact],
                    execution_profile_sha256=None, quality_evidence_sha256_value=None,
                    provider_task_id=None, error=None, simulated=True,
                )
            except Exception as exc:
                record(
                    failure_receipt("crop", input_artifact, f"media_transform:{exc}"),
                    terminal_state="failed",
                )
                return finish_terminal()
            record(receipt)
        elif stage == "supplement":
            if checkpoint["cancel_requested"]:
                result = cancel_current_stage()
                if result is not None:
                    return result
                continue
            input_artifact = stage_input("supplement")
            try:
                content = capability.store.get(input_artifact["artifact_ref"])
                supplemented = SimulatedMediaProcessor.supplement(
                    content, supplement_stage["segments"],
                )
                output_artifact = build_artifact_descriptor(
                    capability.store.put(SimulatedMediaProcessor.concatenate([supplemented])),
                    "video/mp4",
                )
                receipt = build_stage_receipt(
                    receipt_id=_receipt_id(run_id, "supplement"), run_id=run_id,
                    stage="supplement", attempt=1, status="succeeded",
                    parent_receipt_sha256=parent_digest(),
                    input_artifacts=[input_artifact], output_artifacts=[output_artifact],
                    execution_profile_sha256=None, quality_evidence_sha256_value=None,
                    provider_task_id=None, error=None, simulated=True,
                )
            except Exception as exc:
                record(
                    failure_receipt("supplement", input_artifact, f"media_transform:{exc}"),
                    terminal_state="failed",
                )
                return finish_terminal()
            record(receipt)
        elif stage == "quality_assessment":
            if checkpoint["cancel_requested"]:
                result = cancel_current_stage()
                if result is not None:
                    return result
                continue
            input_artifact = stage_input("quality_assessment")
            try:
                evidence = build_quality_evidence(
                    input_artifact, quality_stage, evaluator_id=evaluator_id,
                    evaluator_version=evaluator_version, simulated=True,
                )
                receipt = build_stage_receipt(
                    receipt_id=_receipt_id(run_id, "quality_assessment"), run_id=run_id,
                    stage="quality_assessment", attempt=1, status="succeeded",
                    parent_receipt_sha256=parent_digest(),
                    input_artifacts=[input_artifact], output_artifacts=[],
                    execution_profile_sha256=None,
                    quality_evidence_sha256_value=quality_evidence_sha256(evidence),
                    provider_task_id=None, error=None, simulated=True,
                )
            except Exception as exc:
                record(
                    failure_receipt(
                        "quality_assessment", input_artifact,
                        f"quality_evidence:{exc}",
                    ),
                    terminal_state="failed",
                )
                return finish_terminal()
            if evidence["overall_decision"] != "passed":
                record(
                    receipt, terminal_state="quality_rejected",
                    quality_evidence=evidence, latest_artifact=input_artifact,
                )
                return finish_terminal()
            record(receipt, quality_evidence=evidence)
        elif stage == "fine_generation":
            fine = pipeline.get("fine_request")
            input_artifact = stage_input("fine_generation")
            if not isinstance(fine, dict) or not isinstance(fine.get("request"), dict):
                record(
                    failure_receipt(
                        "fine_generation", input_artifact,
                        "fine_request_missing_after_quality_pass",
                    ),
                    terminal_state="failed",
                )
                return finish_terminal()
            fine_request = (
                fine_preparation["request"]
                if fine_preparation is not None else fine["request"]
            )
            try:
                expected_fine_profile = build_video_execution_profile(
                    fine_request, stage="fine_generation", profile_id=f"{run_id}_fine",
                    input_artifacts={"source_video": input_artifact},
                    route={"provider": fine["provider"], "model": fine["model"]},
                )
            except Exception as exc:
                record(
                    failure_receipt(
                        "fine_generation", input_artifact,
                        f"fine_profile:{exc.__class__.__name__}",
                    ),
                    terminal_state="failed",
                )
                return finish_terminal()
            fine_profiles = [
                profile for profile in checkpoint["execution_profiles"]
                if profile["stage"] == "fine_generation"
            ]
            if fine_profiles:
                fine_profile = fine_profiles[0]
                if canonical_json_sha256(fine_profile) != canonical_json_sha256(expected_fine_profile):
                    raise ValueError("checkpoint fine profile does not match the pipeline")
            else:
                fine_profile = expected_fine_profile
                persist(
                    execution_profiles=checkpoint["execution_profiles"] + [fine_profile],
                    current_request_id=fine_request["request_id"],
                )
            result = run_generation("fine_generation", fine_request, fine_profile)
            if result is not None:
                return result
        else:
            raise ValueError("checkpoint has an unsupported next stage")
    return finish_terminal()


def cancel_simulated_artifact_pipeline(
    pipeline: dict[str, Any], capability: TrustedCapabilitySimulator, *,
    runtime_capabilities: Any = (), run_id: str,
    source_image_mime_type: str = "image/png", evaluator_id: str = "simulated-quality",
    evaluator_version: str = "video-quality/v1",
) -> dict[str, Any]:
    """Request durable cancellation and close the run with a cancelled receipt."""

    if not isinstance(pipeline, dict):
        raise ValueError("pipeline must be an object")

    # A completed run has no mutable cancellation state. Delegate it directly
    # to the replay entry point so its immutable pipeline-hash conflict keeps
    # precedence over a malformed alternate payload, preserving idempotent
    # replay diagnostics.
    if capability.get_completed_video_run_record(run_id) is not None:
        return run_simulated_artifact_pipeline(
            pipeline, capability, runtime_capabilities=runtime_capabilities,
            run_id=run_id, source_image_mime_type=source_image_mime_type,
            evaluator_id=evaluator_id, evaluator_version=evaluator_version,
        )

    # A cancel intent is durable state. Validate the supplied active/new
    # pipeline before changing it, otherwise a malformed caller payload could
    # cancel an active run before normal resume discovers its bad stage linkage.
    pipeline = validate_video_pipeline(pipeline)

    # Cancellation of an already terminal run is an idempotent read.  Delegate
    # to the normal resume entry point so it still proves the supplied
    # pipeline matches the terminal manifest before returning it.
    capability.request_run_cancel(run_id)
    return run_simulated_artifact_pipeline(
        pipeline, capability, runtime_capabilities=runtime_capabilities,
        run_id=run_id, source_image_mime_type=source_image_mime_type,
        evaluator_id=evaluator_id, evaluator_version=evaluator_version,
    )

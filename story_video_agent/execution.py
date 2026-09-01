"""Deterministic trusted-capability simulator for integration and recovery tests."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from .artifact_lineage import (
    artifact_sha256_from_ref,
    build_artifact_descriptor,
    build_quality_evidence,
    build_stage_receipt,
    build_video_execution_profile,
    build_video_run,
    canonical_json_sha256,
    quality_evidence_sha256,
    stage_receipt_sha256,
)
from .control_plan import validate_pipeline_control_plans
from .rust_bridge import prepare_rust_execution


class ArtifactStore:
    """Content-addressed immutable storage used by the capability simulator."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def put(self, content: bytes) -> str:
        digest = hashlib.sha256(content).hexdigest()
        target = self.root / digest
        if target.exists() and target.read_bytes() != content:
            raise RuntimeError("artifact digest collision")
        if not target.exists():
            target.write_bytes(content)
        return f"artifact://sha256/{digest}"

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


class TrustedCapabilitySimulator:
    """Simulates the Rust boundary: persistence, budget, retry, cancellation and artifacts."""

    # Keep persisted task states aligned with media-gateway-task-status/v1.  A
    # timeout is a failed task with a machine-readable reason, not a sixth wire
    # status: the Rust gateway exposes bounded polling as a Timeout error.
    TERMINAL = {"succeeded", "failed", "cancelled"}

    def __init__(self, state_path: Path, store: ArtifactStore, provider: FakeProvider,
                 *, budget_fen: int = 10_000, price_fen: int = 100,
                 max_retries: int = 2, timeout_polls: int = 5) -> None:
        self.state_path = Path(state_path)
        self.store = store
        self.provider = provider
        self.budget_fen = budget_fen
        self.price_fen = price_fen
        self.max_retries = max_retries
        self.timeout_polls = timeout_polls
        self.state = self._load()
        if self._migrate_legacy_timeout_tasks():
            self._save()

    def submit(self, request: dict[str, Any], *, idempotency_key: str | None = None) -> dict[str, Any]:
        """Create one task for a canonical request, rejecting ambiguous retries.

        ``request_id`` remains the primary task identifier.  An explicit
        ``idempotency_key`` additionally permits equivalent requests with a
        different request ID to reuse the first task without persisting the raw
        key in the state file.
        """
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
            return dict(existing)
        if idempotency_fingerprint is not None:
            existing = self._task_for_idempotency_key(idempotency_fingerprint)
            if existing:
                if existing.get("semantic_fingerprint") != semantic_fingerprint:
                    raise ValueError("idempotency_key is already bound to a different request")
                return dict(existing)
        if self.state["reserved_fen"] + self.state["spent_fen"] + self.price_fen > self.budget_fen:
            raise RuntimeError("budget_exceeded")
        task = {"request_id": request_id, "state": "queued", "poll_count": 0,
                "retry_count": 0, "reserved_fen": self.price_fen, "artifact_ref": None,
                "request_fingerprint": request_fingerprint,
                "semantic_fingerprint": semantic_fingerprint,
                "idempotency_key_fingerprint": idempotency_fingerprint,
                "events": ["submitted"]}
        self.state["tasks"][request_id] = task
        self.state["reserved_fen"] += self.price_fen
        self.provider.create(request_id)
        self._save()
        return dict(task)

    def poll(self, request_id: str) -> dict[str, Any]:
        task = self._task(request_id)
        if task["state"] in self.TERMINAL:
            return dict(task)
        task["poll_count"] += 1
        if task["poll_count"] > self.timeout_polls:
            self._finish_timeout(task)
            return dict(task)
        response = self.provider.poll(request_id)
        state = response.get("state")
        if state in {"queued", "running"}:
            task["state"] = state
            task["events"].append(state)
        elif state == "succeeded":
            try:
                content = base64.b64decode(response["content"], validate=True)
            except Exception as exc:
                self._retry_or_fail(task, f"invalid_download:{exc.__class__.__name__}")
            else:
                task["artifact_ref"] = self.store.put(content)
                self._finish(task, "succeeded", charge=True)
        elif state == "cancelled":
            self._finish(task, "cancelled", charge=False)
        elif state in {"transient_error", "failed"}:
            self._retry_or_fail(task, str(response.get("error", state)))
        else:
            self._retry_or_fail(task, "unknown_provider_state")
        self._save()
        return dict(task)

    def cancel(self, request_id: str) -> dict[str, Any]:
        task = self._task(request_id)
        if task["state"] not in self.TERMINAL:
            self.provider.cancel(request_id)
            self._finish(task, "cancelled", charge=False)
        return dict(task)

    def _retry_or_fail(self, task: dict[str, Any], error: str) -> None:
        task["events"].append(f"error:{error}")
        if task["retry_count"] < self.max_retries:
            task["retry_count"] += 1
            task["state"] = "queued"
            task["events"].append(f"retry:{task['retry_count']}")
        else:
            task["error"] = error
            self._finish(task, "failed", charge=False)

    def _finish_timeout(self, task: dict[str, Any]) -> None:
        """Record timeout using the v1-compatible failed status and reason."""
        task["error"] = "timeout"
        task["events"].append("error:timeout")
        self._finish(task, "failed", charge=False)

    def _finish(self, task: dict[str, Any], state: str, *, charge: bool) -> None:
        if task["reserved_fen"]:
            self.state["reserved_fen"] -= task["reserved_fen"]
            if charge:
                self.state["spent_fen"] += task["reserved_fen"]
            task["reserved_fen"] = 0
        task["state"] = state
        task["events"].append(state)
        self._save()

    def _task(self, request_id: str) -> dict[str, Any]:
        try:
            return self.state["tasks"][request_id]
        except KeyError as exc:
            raise KeyError("unknown request_id") from exc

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

    def _load(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {"tasks": {}, "reserved_fen": 0, "spent_fen": 0}
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def _migrate_legacy_timeout_tasks(self) -> bool:
        """Normalize pre-v1-compatible ``timed_out`` records during recovery."""
        changed = False
        for task in self.state.get("tasks", {}).values():
            if task.get("state") != "timed_out":
                continue
            reservation = task.get("reserved_fen", 0)
            reserved_total = self.state.get("reserved_fen", 0)
            if (not isinstance(reservation, int) or reservation < 0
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
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.state, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        temporary.replace(self.state_path)


def _prepare_pipeline_requests(
    pipeline: dict[str, Any], runtime_capabilities: Any,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    """Validate wire shape and bind every v2 plan before submitting anything."""

    if isinstance(runtime_capabilities, (str, bytes)):
        raise ValueError("runtime_capabilities must be an iterable of strings")
    try:
        # A generator must be materialized once: both coarse and fine
        # preparation consume the capability set.
        runtime_capabilities = tuple(runtime_capabilities)
    except TypeError as exc:
        raise ValueError("runtime_capabilities must be an iterable of strings") from exc
    if not isinstance(pipeline, dict):
        raise ValueError("pipeline must be an object")
    schema = pipeline.get("schema")
    if schema not in {"video-generation-pipeline/v1", "video-generation-pipeline/v2"}:
        raise ValueError("supported video-generation-pipeline schema required")
    stages = pipeline.get("stages")
    if not isinstance(stages, list) or len(stages) < 1 or not isinstance(stages[0], dict):
        raise ValueError("pipeline coarse generation stage is invalid")
    coarse = stages[0].get("request")
    if not isinstance(coarse, dict):
        raise ValueError("pipeline coarse generation request is invalid")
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
    """Execute a pipeline while recording an artifact-linked receipt chain.

    This is the stronger companion to :func:`run_simulated_pipeline`.  Every
    media stage receives the previous stage's immutable artifact descriptor;
    quality evidence names the exact transformed artifact; and fine
    generation is only attempted after a passed evidence record.  The strict
    Rust v1 request remains unchanged, so this function is explicitly
    ``simulated_contract_only`` until a trusted runtime accepts the execution
    profile companion for video input.

    The existing control-plan capability gate is still applied first.  A
    caller must additionally negotiate ``video-execution-profile/v1`` to model
    a runtime that understands the artifact-bound profile.  No real provider,
    evaluator, or Rust deployment is implied by either token.
    """

    if not isinstance(run_id, str) or not run_id.strip():
        run_id = f"run_{uuid4().hex}"
    if not isinstance(source_image_mime_type, str):
        raise ValueError("source_image_mime_type must be a supported MIME type")
    if isinstance(runtime_capabilities, (str, bytes)):
        raise ValueError("runtime_capabilities must be an iterable of strings")
    try:
        # Materialize once: the preparation phase needs the same capability
        # set for coarse and fine, and a generator must not disappear midway.
        capabilities = tuple(runtime_capabilities)
    except TypeError as exc:
        raise ValueError("runtime_capabilities must be an iterable of strings") from exc
    # Reuse the existing wire/control preparation, including strict v1 and
    # companion-plan validation, before allocating a task or receipt.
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
    source_ref = coarse.get("image_artifact_ref")
    source_image = build_artifact_descriptor(source_ref, source_image_mime_type)
    # A content address is not enough for an execution simulation: verify that
    # its bytes exist and still match before it becomes the lineage root.
    capability.store.get(source_image["artifact_ref"])
    profiles: list[dict[str, Any]] = []
    coarse_profile = build_video_execution_profile(
        coarse, stage="coarse_generation", profile_id=f"{run_id}_coarse",
        input_artifacts={"source_image": source_image},
        route={"provider": coarse_stage["provider"], "model": coarse_stage["model"]},
    )
    profiles.append(coarse_profile)
    receipts: list[dict[str, Any]] = []

    def append_receipt(**kwargs: Any) -> dict[str, Any]:
        receipt = build_stage_receipt(**kwargs)
        receipts.append(receipt)
        return receipt

    def parent_digest() -> str | None:
        return stage_receipt_sha256(receipts[-1]) if receipts else None

    def terminal_run(state: str, *, quality_evidence: dict[str, Any] | None = None,
                     latest_artifact: dict[str, str] | None = None,
                     submitted: bool = True) -> dict[str, Any]:
        run = build_video_run(
            run_id=run_id, pipeline=pipeline, state=state,
            execution_profiles=profiles, receipts=receipts,
            quality_evidence=quality_evidence, latest_artifact=latest_artifact,
        )
        result: dict[str, Any] = {
            "state": run["state"], "run": run, "receipts": run["receipts"],
            "submitted": submitted,
        }
        if coarse_preparation["control_plan"] is not None or (
                fine_preparation is not None and fine_preparation["control_plan"] is not None):
            result["control_enforcement"] = "simulated_contract_only"
        return result

    # Profile validation happens before submit, so malformed profile data can
    # never reserve budget or create an orphaned provider task.  A submit
    # failure (for example, budget exhaustion) is still represented by a
    # terminal receipt so callers can persist one closed run manifest.
    try:
        capability.submit(coarse)
    except Exception as exc:
        append_receipt(
            receipt_id=_receipt_id(run_id, "coarse_generation"), run_id=run_id,
            stage="coarse_generation", attempt=1, status="failed",
            parent_receipt_sha256=None, input_artifacts=[source_image], output_artifacts=[],
            execution_profile_sha256=canonical_json_sha256(coarse_profile),
            quality_evidence_sha256_value=None, provider_task_id=None,
            error=f"coarse_execution:{exc.__class__.__name__}", simulated=True,
        )
        return terminal_run("failed", submitted=False)
    coarse_task = _poll_to_terminal(capability, coarse["request_id"])
    if coarse_task["state"] != "succeeded":
        failed_state = "cancelled" if coarse_task["state"] == "cancelled" else "failed"
        append_receipt(
            receipt_id=_receipt_id(run_id, "coarse_generation"), run_id=run_id,
            stage="coarse_generation", attempt=1, status=failed_state,
            parent_receipt_sha256=None, input_artifacts=[source_image], output_artifacts=[],
            execution_profile_sha256=canonical_json_sha256(coarse_profile),
            quality_evidence_sha256_value=None,
            provider_task_id=coarse_task.get("request_id"),
            error=str(coarse_task.get("error") or coarse_task["state"]), simulated=True,
        )
        return terminal_run(failed_state)

    coarse_artifact = build_artifact_descriptor(coarse_task["artifact_ref"], "video/mp4")
    append_receipt(
        receipt_id=_receipt_id(run_id, "coarse_generation"), run_id=run_id,
        stage="coarse_generation", attempt=1, status="succeeded",
        parent_receipt_sha256=None, input_artifacts=[source_image],
        output_artifacts=[coarse_artifact],
        execution_profile_sha256=canonical_json_sha256(coarse_profile),
        quality_evidence_sha256_value=None, provider_task_id=coarse_task.get("request_id"),
        error=None, simulated=True,
    )

    try:
        coarse_content = capability.store.get(coarse_artifact["artifact_ref"])
        cropped_content = SimulatedMediaProcessor.crop(
            coarse_content, crop_stage["start_seconds"], crop_stage["end_seconds"],
        )
        cropped_ref = capability.store.put(cropped_content)
        cropped_artifact = build_artifact_descriptor(cropped_ref, "video/mp4")
        append_receipt(
            receipt_id=_receipt_id(run_id, "crop"), run_id=run_id, stage="crop", attempt=1,
            status="succeeded", parent_receipt_sha256=parent_digest(),
            input_artifacts=[coarse_artifact], output_artifacts=[cropped_artifact],
            execution_profile_sha256=None, quality_evidence_sha256_value=None,
            provider_task_id=None, error=None, simulated=True,
        )
    except Exception as exc:
        append_receipt(
            receipt_id=_receipt_id(run_id, "crop"), run_id=run_id, stage="crop", attempt=1,
            status="failed", parent_receipt_sha256=parent_digest(),
            input_artifacts=[coarse_artifact], output_artifacts=[],
            execution_profile_sha256=None, quality_evidence_sha256_value=None,
            provider_task_id=None, error=f"media_transform:{exc}", simulated=True,
        )
        return terminal_run("failed")

    try:
        cropped_content = capability.store.get(cropped_artifact["artifact_ref"])
        supplemented_content = SimulatedMediaProcessor.supplement(
            cropped_content, supplement_stage["segments"],
        )
        transformed_ref = capability.store.put(
            SimulatedMediaProcessor.concatenate([supplemented_content]),
        )
        transformed_artifact = build_artifact_descriptor(transformed_ref, "video/mp4")
        append_receipt(
            receipt_id=_receipt_id(run_id, "supplement"), run_id=run_id,
            stage="supplement", attempt=1, status="succeeded",
            parent_receipt_sha256=parent_digest(), input_artifacts=[cropped_artifact],
            output_artifacts=[transformed_artifact], execution_profile_sha256=None,
            quality_evidence_sha256_value=None, provider_task_id=None, error=None,
            simulated=True,
        )
    except Exception as exc:
        append_receipt(
            receipt_id=_receipt_id(run_id, "supplement"), run_id=run_id,
            stage="supplement", attempt=1, status="failed",
            parent_receipt_sha256=parent_digest(), input_artifacts=[cropped_artifact],
            output_artifacts=[], execution_profile_sha256=None,
            quality_evidence_sha256_value=None, provider_task_id=None,
            error=f"media_transform:{exc}", simulated=True,
        )
        return terminal_run("failed")

    try:
        quality_evidence = build_quality_evidence(
            transformed_artifact, quality_stage, evaluator_id=evaluator_id,
            evaluator_version=evaluator_version, simulated=True,
        )
        append_receipt(
            receipt_id=_receipt_id(run_id, "quality_assessment"), run_id=run_id,
            stage="quality_assessment", attempt=1, status="succeeded",
            parent_receipt_sha256=parent_digest(), input_artifacts=[transformed_artifact],
            output_artifacts=[], execution_profile_sha256=None,
            quality_evidence_sha256_value=quality_evidence_sha256(quality_evidence),
            provider_task_id=None, error=None, simulated=True,
        )
    except Exception as exc:
        append_receipt(
            receipt_id=_receipt_id(run_id, "quality_assessment"), run_id=run_id,
            stage="quality_assessment", attempt=1, status="failed",
            parent_receipt_sha256=parent_digest(), input_artifacts=[transformed_artifact],
            output_artifacts=[], execution_profile_sha256=None,
            quality_evidence_sha256_value=None, provider_task_id=None,
            error=f"quality_evidence:{exc}", simulated=True,
        )
        return terminal_run("failed")

    if quality_evidence["overall_decision"] != "passed":
        return terminal_run("quality_rejected", quality_evidence=quality_evidence,
                            latest_artifact=transformed_artifact)

    fine = pipeline.get("fine_request")
    if not isinstance(fine, dict) or not isinstance(fine.get("request"), dict):
        append_receipt(
            receipt_id=_receipt_id(run_id, "fine_generation"), run_id=run_id,
            stage="fine_generation", attempt=1, status="failed",
            parent_receipt_sha256=parent_digest(), input_artifacts=[transformed_artifact],
            output_artifacts=[], execution_profile_sha256=None,
            quality_evidence_sha256_value=None, provider_task_id=None,
            error="fine_request_missing_after_quality_pass", simulated=True,
        )
        return terminal_run("failed", quality_evidence=quality_evidence)
    try:
        fine_request = fine_preparation["request"] if fine_preparation is not None else fine["request"]
        fine_profile = build_video_execution_profile(
            fine_request, stage="fine_generation", profile_id=f"{run_id}_fine",
            input_artifacts={"source_video": transformed_artifact},
            route={"provider": fine["provider"], "model": fine["model"]},
        )
    except Exception as exc:
        # This path happens after quality has passed but before an executable
        # profile exists.  It still needs a terminal receipt so the completed
        # coarse/crop/supplement/quality lineage is never left open.
        append_receipt(
            receipt_id=_receipt_id(run_id, "fine_generation"), run_id=run_id,
            stage="fine_generation", attempt=1, status="failed",
            parent_receipt_sha256=parent_digest(), input_artifacts=[transformed_artifact],
            output_artifacts=[], execution_profile_sha256=None,
            quality_evidence_sha256_value=None, provider_task_id=None,
            error=f"fine_profile:{exc.__class__.__name__}", simulated=True,
        )
        return terminal_run("failed", quality_evidence=quality_evidence)
    profiles.append(fine_profile)
    try:
        capability.submit(fine_request)
        fine_task = _poll_to_terminal(capability, fine_request["request_id"])
    except Exception as exc:
        # A provider submit/poll error after earlier stages have succeeded must
        # be recorded in the same append-only run rather than escaping as an
        # exception that leaves no terminal manifest for recovery.
        append_receipt(
            receipt_id=_receipt_id(run_id, "fine_generation"), run_id=run_id,
            stage="fine_generation", attempt=1, status="failed",
            parent_receipt_sha256=parent_digest(), input_artifacts=[transformed_artifact],
            output_artifacts=[], execution_profile_sha256=canonical_json_sha256(fine_profile),
            quality_evidence_sha256_value=None, provider_task_id=None,
            error=f"fine_execution:{exc.__class__.__name__}", simulated=True,
        )
        return terminal_run("failed", quality_evidence=quality_evidence)
    if fine_task["state"] != "succeeded":
        failed_state = "cancelled" if fine_task["state"] == "cancelled" else "failed"
        append_receipt(
            receipt_id=_receipt_id(run_id, "fine_generation"), run_id=run_id,
            stage="fine_generation", attempt=1, status=failed_state,
            parent_receipt_sha256=parent_digest(), input_artifacts=[transformed_artifact],
            output_artifacts=[], execution_profile_sha256=canonical_json_sha256(fine_profile),
            quality_evidence_sha256_value=None, provider_task_id=fine_task.get("request_id"),
            error=str(fine_task.get("error") or fine_task["state"]), simulated=True,
        )
        return terminal_run(failed_state, quality_evidence=quality_evidence)
    fine_artifact = build_artifact_descriptor(fine_task["artifact_ref"], "video/mp4")
    append_receipt(
        receipt_id=_receipt_id(run_id, "fine_generation"), run_id=run_id,
        stage="fine_generation", attempt=1, status="succeeded",
        parent_receipt_sha256=parent_digest(), input_artifacts=[transformed_artifact],
        output_artifacts=[fine_artifact],
        execution_profile_sha256=canonical_json_sha256(fine_profile),
        quality_evidence_sha256_value=None, provider_task_id=fine_task.get("request_id"),
        error=None, simulated=True,
    )
    return terminal_run("succeeded", quality_evidence=quality_evidence,
                        latest_artifact=fine_artifact)

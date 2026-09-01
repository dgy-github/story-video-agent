"""Deterministic trusted-capability simulator for integration and recovery tests."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any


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
        prefix = "artifact://sha256/"
        if not ref.startswith(prefix) or len(ref) != len(prefix) + 64:
            raise ValueError("invalid artifact reference")
        digest = ref[len(prefix):]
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

    TERMINAL = {"succeeded", "failed", "cancelled", "timed_out"}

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

    def submit(self, request: dict[str, Any]) -> dict[str, Any]:
        request_id = request.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            raise ValueError("request_id is required")
        existing = self.state["tasks"].get(request_id)
        if existing:
            return dict(existing)
        if self.state["reserved_fen"] + self.state["spent_fen"] + self.price_fen > self.budget_fen:
            raise RuntimeError("budget_exceeded")
        task = {"request_id": request_id, "state": "queued", "poll_count": 0,
                "retry_count": 0, "reserved_fen": self.price_fen, "artifact_ref": None,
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
            self._finish(task, "timed_out", charge=False)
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

    def _load(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {"tasks": {}, "reserved_fen": 0, "spent_fen": 0}
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.state, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        temporary.replace(self.state_path)


def run_simulated_pipeline(pipeline: dict[str, Any], capability: TrustedCapabilitySimulator) -> dict[str, Any]:
    """Run coarse and optional fine requests, including deterministic media operations."""
    coarse = pipeline["stages"][0]["request"]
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
        return {"state": "quality_rejected", "coarse": task, "edited_artifact_ref": edited_ref}
    capability.submit(fine["request"])
    fine_task = capability.poll(fine["request"]["request_id"])
    while fine_task["state"] not in capability.TERMINAL:
        fine_task = capability.poll(fine["request"]["request_id"])
    return {"state": fine_task["state"], "coarse": task, "edited_artifact_ref": edited_ref,
            "fine": fine_task}

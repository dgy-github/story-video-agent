"""DashScope Wan async video adapter, aligned with BugleCat's Rust provider."""
from __future__ import annotations
import json
import os
from urllib import request as http_request, error as http_error

DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/api/v1"
DEFAULT_VIDEO_MODEL = "wan2.1-t2v-turbo"


class DashScopeWanAdapter:
    @classmethod
    def from_environment(cls, *, base_url: str = DEFAULT_BASE_URL, timeout: float = 30.0,
                         max_polls: int = 150) -> "DashScopeWanAdapter":
        """Load key using BugleCat-compatible precedence without exposing its value."""
        key = (os.getenv("DASHSCOPE_WORKSPACE_KEY") or os.getenv("NANOCODEX_DASHSCOPE_WORKSPACE_KEY") or
               os.getenv("DASHSCOPE_API_KEY") or os.getenv("NANOCODEX_VL_API_KEY"))
        if not key:
            # ``vl_api_key`` is a config field, not normally an environment variable;
            # callers should pass its value explicitly after secure config loading.
            raise ValueError("DashScope key not configured; provide workspace/API key explicitly")
        return cls(key, base_url=base_url, timeout=timeout, max_polls=max_polls)

    def __init__(self, api_key: str, *, base_url: str = DEFAULT_BASE_URL,
                 timeout: float = 30.0, max_polls: int = 150):
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError("DashScope API key is required")
        if max_polls < 1:
            raise ValueError("max_polls must be positive")
        self._api_key, self.base_url, self.timeout, self.max_polls = api_key, base_url.rstrip("/"), timeout, max_polls

    def _call(self, method: str, path: str, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = http_request.Request(self.base_url + path, data=data, method=method,
                                   headers={"Authorization": f"Bearer {self._api_key}",
                                            "Content-Type": "application/json",
                                            "X-DashScope-Async": "enable"})
        try:
            with http_request.urlopen(req, timeout=self.timeout) as response:
                body = response.read()
                return json.loads(body) if body else {}
        except http_error.HTTPError as exc:
            try: detail = json.loads(exc.read())
            except Exception: detail = {}
            code = detail.get("code", "unknown") if isinstance(detail, dict) else "unknown"
            message = detail.get("message", "未知错误") if isinstance(detail, dict) else "未知错误"
            raise RuntimeError(f"DashScope HTTP {exc.code} {code}: {message}") from exc

    def submit(self, prompt: str, *, duration_seconds: int = 5, size: str = "1280*720",
               negative_prompt: str | None = None, model: str = DEFAULT_VIDEO_MODEL) -> str:
        if not isinstance(prompt, str) or not prompt.strip() or not 1 <= duration_seconds <= 10:
            raise ValueError("prompt and duration (1-10 seconds) are required")
        body = {"model": model, "input": {"prompt": prompt},
                "parameters": {"size": size, "duration": duration_seconds, "prompt_extend": True}}
        if negative_prompt and negative_prompt.strip(): body["input"]["negative_prompt"] = negative_prompt
        result = self._call("POST", "/services/aigc/video-generation/video-synthesis", body)
        task_id = result.get("output", {}).get("task_id") if isinstance(result, dict) else None
        if not isinstance(task_id, str) or not task_id: raise RuntimeError("DashScope response missing task_id")
        return task_id

    def poll(self, task_id: str) -> dict:
        result = self._call("GET", f"/tasks/{task_id}")
        output = result.get("output", {}) if isinstance(result, dict) else {}
        raw = output.get("task_status", "")
        state = {"PENDING": "queued", "RUNNING": "running", "SUCCEEDED": "succeeded",
                 "FAILED": "failed", "CANCELED": "cancelled", "CANCELLED": "cancelled"}.get(raw, "unknown")
        urls = [output[k] for k in ("video_url", "url") if isinstance(output.get(k), str)]
        urls.extend(item["url"] for item in output.get("results", []) if isinstance(item, dict) and isinstance(item.get("url"), str))
        return {"state": state, "task_id": task_id, "urls": urls,
                "error": result.get("message") or output.get("message")}

    def wait(self, task_id: str) -> dict:
        for _ in range(self.max_polls):
            result = self.poll(task_id)
            if result["state"] in {"succeeded", "failed", "cancelled", "unknown"}:
                if result["state"] == "succeeded" and not result["urls"]:
                    raise RuntimeError("DashScope succeeded without video URL")
                if result["state"] == "unknown": raise RuntimeError("unknown DashScope task status")
                return result
        raise TimeoutError("DashScope task polling timed out")

    def generate(self, prompt: str, **kwargs) -> dict:
        return self.wait(self.submit(prompt, **kwargs))

    def cancel(self, task_id: str) -> None:
        """Refuse an unverified provider cancellation endpoint.

        BugleCat establishes submission and task polling for this model but not
        a cancellation operation.  The caller must use the Rust capability's
        persisted task state until an official endpoint is verified.
        """
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id is required")
        raise NotImplementedError("DashScope task cancellation is not verified")

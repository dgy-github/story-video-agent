"""DashScope Wan async video adapter, aligned with BugleCat's Rust provider."""
from __future__ import annotations
import json
import math
import os
import time
from urllib import request as http_request, error as http_error
from urllib.parse import quote, urlsplit

DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/api/v1"
DEFAULT_VIDEO_MODEL = "wan2.1-t2v-turbo"
DEFAULT_MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class _NoRedirect(http_request.HTTPRedirectHandler):
    """Make a bearer-token request fail rather than follow a redirect."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class DashScopeWanAdapter:
    @classmethod
    def from_environment(cls, *, base_url: str = DEFAULT_BASE_URL, timeout: float = 30.0,
                         max_polls: int = 150,
                         poll_interval_seconds: float = 15.0,
                         max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES) -> "DashScopeWanAdapter":
        """Load key using BugleCat-compatible precedence without exposing its value."""
        key = (os.getenv("DASHSCOPE_WORKSPACE_KEY") or os.getenv("NANOCODEX_DASHSCOPE_WORKSPACE_KEY") or
               os.getenv("DASHSCOPE_API_KEY") or os.getenv("NANOCODEX_VL_API_KEY"))
        if not key:
            # ``vl_api_key`` is a config field, not normally an environment variable;
            # callers should pass its value explicitly after secure config loading.
            raise ValueError("DashScope key not configured; provide workspace/API key explicitly")
        return cls(key, base_url=base_url, timeout=timeout, max_polls=max_polls,
                   poll_interval_seconds=poll_interval_seconds,
                   max_response_bytes=max_response_bytes)

    def __init__(self, api_key: str, *, base_url: str = DEFAULT_BASE_URL,
                 timeout: float = 30.0, max_polls: int = 150,
                 poll_interval_seconds: float = 15.0,
                 max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES):
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError("DashScope API key is required")
        if not isinstance(base_url, str):
            raise ValueError("DashScope base_url must be a string")
        try:
            parsed = urlsplit(base_url)
        except ValueError as exc:
            raise ValueError("DashScope base_url is invalid") from exc
        try:
            parsed.port
        except ValueError as exc:
            raise ValueError("DashScope base_url has an invalid port") from exc
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("DashScope base_url must be an absolute HTTP(S) URL")
        if ("@" in parsed.netloc or parsed.username or parsed.password
                or parsed.query or parsed.fragment
                or "?" in base_url or "#" in base_url):
            raise ValueError("DashScope base_url cannot contain credentials or query state")
        if (not isinstance(timeout, (int, float)) or isinstance(timeout, bool)
                or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("timeout must be a finite positive number")
        if (not isinstance(max_polls, int) or isinstance(max_polls, bool)
                or max_polls < 1):
            raise ValueError("max_polls must be positive")
        if (not isinstance(poll_interval_seconds, (int, float))
                or isinstance(poll_interval_seconds, bool)
                or not math.isfinite(poll_interval_seconds)
                or poll_interval_seconds <= 0):
            raise ValueError("poll_interval_seconds must be a finite positive number")
        if (not isinstance(max_response_bytes, int)
                or isinstance(max_response_bytes, bool) or max_response_bytes < 1):
            raise ValueError("max_response_bytes must be positive")
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)
        self.max_polls = max_polls
        self.poll_interval_seconds = float(poll_interval_seconds)
        self.max_response_bytes = max_response_bytes
        # urllib follows redirects by default, unlike mature HTTP clients that
        # remove Authorization when the redirect target changes origin. This
        # adapter instead rejects any redirect, so its bearer key can only go
        # to the explicitly configured endpoint (or its configured proxy).
        self._opener = http_request.build_opener(_NoRedirect())

    @staticmethod
    def _validate_task_id(task_id: str) -> str:
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id is required")
        return task_id

    @staticmethod
    def _read_limited(response, limit: int) -> bytes:
        """Read one provider response without allowing unbounded buffering."""

        declared = response.headers.get("Content-Length")
        if declared is not None:
            try:
                declared_size = int(declared)
            except ValueError as exc:
                raise RuntimeError("dashscope_invalid_content_length") from exc
            if declared_size < 0 or declared_size > limit:
                raise RuntimeError("dashscope_response_too_large")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = response.read(min(64 * 1024, limit - total + 1))
            if not chunk:
                return b"".join(chunks)
            total += len(chunk)
            if total > limit:
                raise RuntimeError("dashscope_response_too_large")
            chunks.append(chunk)

    def _decode_response(self, response) -> dict:
        body = self._read_limited(response, self.max_response_bytes)
        if not body:
            return {}
        try:
            value = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("DashScope response is not valid JSON") from exc
        if not isinstance(value, dict):
            raise RuntimeError("DashScope response must be an object")
        return value

    @staticmethod
    def _output_object(result: dict) -> dict:
        output = result.get("output")
        if not isinstance(output, dict):
            raise RuntimeError("DashScope response missing output object")
        return output

    def _call(self, method: str, path: str, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = http_request.Request(self.base_url + path, data=data, method=method,
                                   headers={"Authorization": f"Bearer {self._api_key}",
                                            "Content-Type": "application/json",
                                            "X-DashScope-Async": "enable"})
        try:
            with self._opener.open(req, timeout=self.timeout) as response:
                return self._decode_response(response)
        except http_error.HTTPError as exc:
            detail: dict = {}
            try:
                body = self._read_limited(exc, self.max_response_bytes)
                value = json.loads(body) if body else {}
                if isinstance(value, dict):
                    detail = value
            except RuntimeError:
                raise
            except (UnicodeDecodeError, json.JSONDecodeError):
                pass
            code = detail.get("code", "unknown")
            message = detail.get("message", "未知错误")
            if not isinstance(code, str):
                code = "unknown"
            if not isinstance(message, str):
                message = "未知错误"
            message = message.replace("\r", " ").replace("\n", " ")[:1024]
            raise RuntimeError(f"DashScope HTTP {exc.code} {code}: {message}") from exc

    def submit(self, prompt: str, *, duration_seconds: int = 5, size: str = "1280*720",
               negative_prompt: str | None = None, model: str = DEFAULT_VIDEO_MODEL) -> str:
        if (not isinstance(prompt, str) or not prompt.strip()
                or not isinstance(duration_seconds, int)
                or isinstance(duration_seconds, bool)
                or not 1 <= duration_seconds <= 10):
            raise ValueError("prompt and duration (1-10 seconds) are required")
        if not isinstance(size, str) or not size.strip():
            raise ValueError("size must be a non-empty string")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must be a non-empty string")
        if negative_prompt is not None and not isinstance(negative_prompt, str):
            raise ValueError("negative_prompt must be a string or None")
        body = {"model": model, "input": {"prompt": prompt},
                "parameters": {"size": size, "duration": duration_seconds, "prompt_extend": True}}
        if negative_prompt and negative_prompt.strip(): body["input"]["negative_prompt"] = negative_prompt
        result = self._call("POST", "/services/aigc/video-generation/video-synthesis", body)
        task_id = self._output_object(result).get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            raise RuntimeError("DashScope response missing task_id")
        return task_id

    def poll(self, task_id: str) -> dict:
        task_id = self._validate_task_id(task_id)
        result = self._call("GET", f"/tasks/{quote(task_id, safe='')}")
        output = self._output_object(result)
        raw = output.get("task_status", "")
        state = {"PENDING": "queued", "RUNNING": "running", "SUCCEEDED": "succeeded",
                 "FAILED": "failed", "CANCELED": "cancelled", "CANCELLED": "cancelled"}.get(raw, "unknown")
        urls = [output[k] for k in ("video_url", "url") if isinstance(output.get(k), str)]
        results = output.get("results", [])
        if not isinstance(results, list):
            raise RuntimeError("DashScope response has invalid results")
        urls.extend(item["url"] for item in results if isinstance(item, dict) and isinstance(item.get("url"), str))
        return {"state": state, "task_id": task_id, "urls": urls,
                "error": result.get("message") or output.get("message")}

    def wait(self, task_id: str) -> dict:
        task_id = self._validate_task_id(task_id)
        for attempt in range(self.max_polls):
            result = self.poll(task_id)
            if result["state"] in {"succeeded", "failed", "cancelled", "unknown"}:
                if result["state"] == "succeeded" and not result["urls"]:
                    raise RuntimeError("DashScope succeeded without video URL")
                if result["state"] == "unknown": raise RuntimeError("unknown DashScope task status")
                return result
            if attempt + 1 < self.max_polls:
                time.sleep(self.poll_interval_seconds)
        raise TimeoutError("DashScope task polling timed out")

    def generate(self, prompt: str, **kwargs) -> dict:
        return self.wait(self.submit(prompt, **kwargs))

    def cancel(self, task_id: str) -> None:
        """Refuse an unverified provider cancellation endpoint.

        BugleCat establishes submission and task polling for this model but not
        a cancellation operation.  The caller must use the Rust capability's
        persisted task state until an official endpoint is verified.
        """
        self._validate_task_id(task_id)
        raise NotImplementedError("DashScope task cancellation is not verified")

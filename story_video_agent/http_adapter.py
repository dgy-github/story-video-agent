"""HTTP adapter for self-hosted ComfyUI (including Wan/LTX workflows).

ComfyUI is an Apache/GPL self-hosted runtime; this adapter only speaks its
documented local endpoints and never manages credentials or cloud billing.
"""
from __future__ import annotations
import json
from urllib import request as http_request, error as http_error


class ComfyUIAdapter:
    def __init__(self, base_url: str, *, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _call(self, method: str, path: str, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = http_request.Request(self.base_url + path, data=data, method=method,
                                   headers={"Content-Type": "application/json"})
        try:
            with http_request.urlopen(req, timeout=self.timeout) as response:
                body = response.read()
                return json.loads(body) if body else {}
        except http_error.HTTPError as exc:
            raise RuntimeError(f"comfy_http_{exc.code}") from exc

    def submit(self, workflow: dict, *, client_id: str | None = None) -> str:
        payload = {"prompt": workflow}
        if client_id:
            payload["client_id"] = client_id
        result = self._call("POST", "/prompt", payload)
        prompt_id = result.get("prompt_id")
        if not isinstance(prompt_id, str) or not prompt_id:
            raise RuntimeError("comfy_invalid_submit_response")
        return prompt_id

    def history(self, prompt_id: str) -> dict:
        result = self._call("GET", f"/history/{prompt_id}")
        return result.get(prompt_id, result) if isinstance(result, dict) else {}

    def cancel(self, prompt_id: str) -> None:
        self._call("POST", "/interrupt", {"prompt_id": prompt_id})

    @staticmethod
    def output_reference(history: dict) -> tuple[str, int] | None:
        outputs = history.get("outputs", {}) if isinstance(history, dict) else {}
        for node in outputs.values() if isinstance(outputs, dict) else ():
            for image in node.get("images", []) if isinstance(node, dict) else ():
                filename, subfolder, folder_type = image.get("filename"), image.get("subfolder", ""), image.get("type", "output")
                if isinstance(filename, str) and filename:
                    return f"/view?filename={filename}&subfolder={subfolder}&type={folder_type}", 0
            for video in node.get("gifs", []) if isinstance(node, dict) else ():
                filename, subfolder, folder_type = video.get("filename"), video.get("subfolder", ""), video.get("type", "output")
                if isinstance(filename, str) and filename:
                    return f"/view?filename={filename}&subfolder={subfolder}&type={folder_type}", 0
        return None

    def download(self, path: str) -> bytes:
        if not path.startswith("/") or ".." in path:
            raise ValueError("invalid ComfyUI output path")
        req = http_request.Request(self.base_url + path, method="GET")
        try:
            with http_request.urlopen(req, timeout=self.timeout) as response:
                return response.read()
        except http_error.HTTPError as exc:
            raise RuntimeError(f"comfy_http_{exc.code}") from exc

    def run_to_artifact(self, workflow: dict, store, *, client_id: str | None = None,
                        max_polls: int = 30) -> dict:
        """Execute a local workflow and persist its output in the supplied store."""
        if max_polls < 1:
            raise ValueError("max_polls must be positive")
        prompt_id = self.submit(workflow, client_id=client_id)
        for _ in range(max_polls):
            history = self.history(prompt_id)
            status = history.get("status", {}) if isinstance(history, dict) else {}
            if status.get("completed"):
                output = self.output_reference(history)
                if output is None:
                    raise RuntimeError("comfy_completed_without_output")
                content = self.download(output[0])
                return {"state": "succeeded", "prompt_id": prompt_id,
                        "artifact_ref": store.put(content)}
            if status.get("status_str") in {"error", "failed"}:
                raise RuntimeError("comfy_generation_failed")
        raise TimeoutError("comfy_poll_timeout")

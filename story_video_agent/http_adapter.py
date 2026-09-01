"""HTTP adapter for self-hosted ComfyUI (including Wan/LTX workflows).

ComfyUI is an Apache/GPL self-hosted runtime; this adapter only speaks its
documented local endpoints and never manages credentials or cloud billing.
"""
from __future__ import annotations
import json
from urllib import parse as http_parse
from urllib import request as http_request, error as http_error


class ComfyUIAdapter:
    _OUTPUT_TYPES = frozenset({"output", "temp"})
    _ANNOTATED_SUFFIXES = ("[output]", "[input]", "[temp]")
    _WINDOWS_RESERVED_NAMES = frozenset({
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{number}" for number in range(1, 10)),
        *(f"LPT{number}" for number in range(1, 10)),
    })

    def __init__(self, base_url: str, *, timeout: float = 10.0,
                 max_response_bytes: int = 2 * 1024 * 1024,
                 max_download_bytes: int = 512 * 1024 * 1024):
        if not isinstance(base_url, str):
            raise ValueError("ComfyUI base_url must be a string")
        parsed = http_parse.urlsplit(base_url)
        try:
            parsed.port
        except ValueError as exc:
            raise ValueError("ComfyUI base_url has an invalid port") from exc
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("ComfyUI base_url must be an absolute HTTP(S) URL")
        if ("@" in parsed.netloc or parsed.username or parsed.password
                or parsed.query or parsed.fragment
                or "?" in base_url or "#" in base_url):
            raise ValueError("ComfyUI base_url cannot contain credentials or query state")
        if (not isinstance(timeout, (int, float)) or isinstance(timeout, bool)
                or timeout <= 0):
            raise ValueError("timeout must be positive")
        if (not isinstance(max_response_bytes, int) or isinstance(max_response_bytes, bool)
                or not isinstance(max_download_bytes, int) or isinstance(max_download_bytes, bool)
                or max_response_bytes < 1 or max_download_bytes < 1):
            raise ValueError("response limits must be positive")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_response_bytes = max_response_bytes
        self.max_download_bytes = max_download_bytes

    @staticmethod
    def _read_limited(response, limit: int) -> bytes:
        declared = response.headers.get("Content-Length")
        if declared is not None:
            try:
                declared_size = int(declared)
                if declared_size < 0 or declared_size > limit:
                    raise RuntimeError("comfy_response_too_large")
            except ValueError:
                raise RuntimeError("comfy_invalid_content_length")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = response.read(min(64 * 1024, limit - total + 1))
            if not chunk:
                return b"".join(chunks)
            total += len(chunk)
            if total > limit:
                raise RuntimeError("comfy_response_too_large")
            chunks.append(chunk)

    @classmethod
    def _is_windows_reserved_name(cls, value: str) -> bool:
        """Handle Windows device aliases without using a version-specific API."""
        stem = value.split(".", 1)[0].rstrip(" .").upper()
        return stem in cls._WINDOWS_RESERVED_NAMES

    @staticmethod
    def _is_dot_component(value: str) -> bool:
        """Account for Windows trimming trailing dots/spaces in path names."""
        return value.rstrip(" .") in {"", ".", ".."}

    @classmethod
    def _validate_output_location(cls, filename: str, subfolder: str,
                                  folder_type: str) -> None:
        """Reject values that could escape ComfyUI's output namespace.

        ComfyUI separates a filename from its optional relative subfolder.  We
        preserve that distinction rather than accepting an arbitrary `/view`
        query from a remote history response.
        """
        if not isinstance(filename, str) or not filename:
            raise ValueError("ComfyUI output filename is required")
        if not isinstance(subfolder, str) or not isinstance(folder_type, str):
            raise ValueError("invalid ComfyUI output location")
        for value in (filename, subfolder, folder_type):
            if any(not char.isprintable() for char in value):
                raise ValueError("invalid ComfyUI output location")
        if ("/" in filename or "\\" in filename or ":" in filename
                or filename.endswith(cls._ANNOTATED_SUFFIXES)
                or cls._is_dot_component(filename)
                or cls._is_windows_reserved_name(filename)):
            raise ValueError("invalid ComfyUI output filename")
        if ":" in subfolder or "\\" in subfolder or any(
                cls._is_dot_component(part) or cls._is_windows_reserved_name(part)
                for part in subfolder.split("/") if subfolder):
            raise ValueError("invalid ComfyUI output subfolder")
        if folder_type not in cls._OUTPUT_TYPES:
            raise ValueError("invalid ComfyUI output type")

    def _call(self, method: str, path: str, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = http_request.Request(self.base_url + path, data=data, method=method,
                                   headers={"Content-Type": "application/json"})
        try:
            with http_request.urlopen(req, timeout=self.timeout) as response:
                body = self._read_limited(response, self.max_response_bytes)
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
        if not isinstance(prompt_id, str) or not prompt_id.strip():
            raise ValueError("prompt_id is required")
        result = self._call("GET", f"/history/{http_parse.quote(prompt_id, safe='')}")
        return result.get(prompt_id, result) if isinstance(result, dict) else {}

    def cancel(self, prompt_id: str) -> None:
        if not isinstance(prompt_id, str) or not prompt_id.strip():
            raise ValueError("prompt_id is required")
        self._call("POST", "/interrupt", {"prompt_id": prompt_id})

    @staticmethod
    def output_reference(history: dict) -> tuple[str, int] | None:
        outputs = history.get("outputs", {}) if isinstance(history, dict) else {}
        for node in outputs.values() if isinstance(outputs, dict) else ():
            images = node.get("images", ()) if isinstance(node, dict) else ()
            for image in images if isinstance(images, (list, tuple)) else ():
                if not isinstance(image, dict):
                    continue
                filename = image.get("filename")
                subfolder = image.get("subfolder", "")
                folder_type = image.get("type", "output")
                if isinstance(filename, str) and filename:
                    if not isinstance(subfolder, str) or not isinstance(folder_type, str):
                        continue
                    try:
                        ComfyUIAdapter._validate_output_location(
                            filename, subfolder, folder_type,
                        )
                    except ValueError:
                        continue
                    query = http_parse.urlencode({
                        "filename": filename,
                        "subfolder": subfolder,
                        "type": folder_type,
                    })
                    return f"/view?{query}", 0
            videos = node.get("gifs", ()) if isinstance(node, dict) else ()
            for video in videos if isinstance(videos, (list, tuple)) else ():
                if not isinstance(video, dict):
                    continue
                filename = video.get("filename")
                subfolder = video.get("subfolder", "")
                folder_type = video.get("type", "output")
                if isinstance(filename, str) and filename:
                    if not isinstance(subfolder, str) or not isinstance(folder_type, str):
                        continue
                    try:
                        ComfyUIAdapter._validate_output_location(
                            filename, subfolder, folder_type,
                        )
                    except ValueError:
                        continue
                    query = http_parse.urlencode({
                        "filename": filename,
                        "subfolder": subfolder,
                        "type": folder_type,
                    })
                    return f"/view?{query}", 0
        return None

    def download(self, path: str) -> bytes:
        if not isinstance(path, str):
            raise ValueError("invalid ComfyUI output path")
        parsed = http_parse.urlsplit(path)
        if (not path.startswith("/") or parsed.scheme or parsed.netloc
                or parsed.fragment or parsed.path != "/view"):
            raise ValueError("invalid ComfyUI output path")
        query = http_parse.parse_qs(parsed.query, keep_blank_values=True)
        if (set(query) != {"filename", "subfolder", "type"}
                or not all(key in query and len(query[key]) == 1
                   for key in ("filename", "subfolder", "type"))):
            raise ValueError("invalid ComfyUI output query")
        filename, subfolder, folder_type = (
            query["filename"][0], query["subfolder"][0], query["type"][0],
        )
        self._validate_output_location(filename, subfolder, folder_type)
        canonical_query = http_parse.urlencode({
            "filename": filename,
            "subfolder": subfolder,
            "type": folder_type,
        })
        req = http_request.Request(self.base_url + f"/view?{canonical_query}", method="GET")
        try:
            with http_request.urlopen(req, timeout=self.timeout) as response:
                return self._read_limited(response, self.max_download_bytes)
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

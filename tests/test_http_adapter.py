import tempfile
import io
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from story_video_agent import ArtifactStore
from story_video_agent import ComfyUIAdapter


class _LimitedResponse:
    def __init__(self, body: bytes, headers: dict[str, str] | None = None):
        self._body = io.BytesIO(body)
        self.headers = headers or {}

    def read(self, amount: int = -1) -> bytes:
        return self._body.read(amount)


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass
    def do_POST(self):
        size = int(self.headers.get("Content-Length", 0)); self.server.last = json.loads(self.rfile.read(size) or b"{}")
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(json.dumps({"prompt_id": "p-1"} if self.path == "/prompt" else {}).encode())
    def do_GET(self):
        self.server.last_path = self.path
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        if self.path == "/history/p-1":
            body = {"p-1": {"status": {"completed": True}, "outputs": {"9": {"gifs": [{"filename": "x.mp4", "subfolder": "", "type": "output"}]}}}}
            self.wfile.write(json.dumps(body).encode())
        elif self.path.startswith("/history/"):
            self.wfile.write(b"{}")
        else: self.wfile.write(b"fake-bytes")


class HttpAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _Handler); cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True); cls.thread.start()
        cls.adapter = ComfyUIAdapter(f"http://127.0.0.1:{cls.server.server_port}")
    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join()
        cls.server.server_close()

    def test_comfy_submit_history_download_cancel(self):
        pid = self.adapter.submit({"3": {"class_type": "SaveVideo", "inputs": {}}}, client_id="c1")
        self.assertEqual(pid, "p-1"); self.assertEqual(self.server.last["client_id"], "c1")
        history = self.adapter.history(pid)
        path, _ = self.adapter.output_reference(history)
        self.assertEqual(self.adapter.download(path), b"fake-bytes")
        self.adapter.cancel(pid)

    def test_rejects_unsafe_download_path(self):
        for path in (
            "/../secret",
            "https://example.test/view?filename=x&subfolder=&type=output",
            "//example.test/view?filename=x&subfolder=&type=output",
            "/history/p-1",
            "/view?filename=x&type=output",
            "/view?filename=x&subfolder=&type=output&preview=webp",
            "/view?filename=x&filename=y&subfolder=&type=output",
            "/view?filename=..%2Fsecret&subfolder=&type=output",
            "/view?filename=x&subfolder=..%2Fsecret&type=output",
            "/view?filename=x&subfolder=&type=..%2Finput",
            "/view?filename=C%3Asecret&subfolder=&type=output",
            "/view?filename=x&subfolder=C%3Asecret&type=output",
            "/view?filename=NUL&subfolder=&type=output",
            "/view?filename=x&subfolder=CON&type=output",
            "/view?filename=NUL.txt&subfolder=&type=output",
            "/view?filename=..%20&subfolder=&type=output",
            "/view?filename=x&subfolder=..%20&type=output",
            "/view?filename=secret.mp4%20%5Binput%5D&subfolder=&type=output",
            "/view?filename=secret.mp4%5Btemp%5D&subfolder=&type=output",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.adapter.download(path)

    def test_output_reference_encodes_output_metadata(self):
        history = {"outputs": {"9": {"gifs": [{
            "filename": "clip & #.mp4", "subfolder": "alt/a b", "type": "output",
        }]}}}
        self.assertEqual(
            ComfyUIAdapter.output_reference(history),
            ("/view?filename=clip+%26+%23.mp4&subfolder=alt%2Fa+b&type=output", 0),
        )
        self.assertIsNone(ComfyUIAdapter.output_reference({"outputs": {"9": {"gifs": [{
            "filename": "../secret.mp4", "subfolder": "", "type": "output",
        }]}}}))
        self.assertIsNone(ComfyUIAdapter.output_reference({"outputs": {"9": {"gifs": [{
            "filename": "secret.mp4[input]", "subfolder": "", "type": "output",
        }]}}}))

    def test_output_reference_skips_malformed_entries(self):
        history = {"outputs": {"9": {
            "images": [None, {"filename": "ok.png", "subfolder": "", "type": "output"}],
            "gifs": None,
        }}}
        self.assertEqual(
            ComfyUIAdapter.output_reference(history),
            ("/view?filename=ok.png&subfolder=&type=output", 0),
        )
        self.assertIsNone(ComfyUIAdapter.output_reference({"outputs": {"9": {
            "images": None, "gifs": "not-a-list",
        }}}))

    def test_history_encodes_prompt_id_path_segment(self):
        self.assertEqual(self.adapter.history("p/1?retry%20"), {})
        self.assertEqual(self.server.last_path, "/history/p%2F1%3Fretry%2520")

    def test_rejects_invalid_base_url_and_limits(self):
        for base_url in (
            "127.0.0.1:8188",
            "ftp://127.0.0.1:8188",
            "http://user:pass@127.0.0.1:8188",
            "http://@127.0.0.1:8188",
            "http://127.0.0.1:8188?tenant=one",
            "http://127.0.0.1:8188?",
            "http://127.0.0.1:8188#fragment",
            "http://127.0.0.1:8188#",
            "http://127.0.0.1:not-a-port",
        ):
            with self.subTest(base_url=base_url), self.assertRaises(ValueError):
                ComfyUIAdapter(base_url)
        for kwargs in (
            {"timeout": 0},
            {"max_response_bytes": 0},
            {"max_download_bytes": 0},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                ComfyUIAdapter("http://127.0.0.1", **kwargs)

    def test_response_and_download_size_limits(self):
        with self.assertRaisesRegex(RuntimeError, "comfy_response_too_large"):
            ComfyUIAdapter._read_limited(_LimitedResponse(b"1234"), 3)
        with self.assertRaisesRegex(RuntimeError, "comfy_response_too_large"):
            ComfyUIAdapter._read_limited(
                _LimitedResponse(b"123", {"Content-Length": "4"}), 3,
            )
        with self.assertRaisesRegex(RuntimeError, "comfy_invalid_content_length"):
            ComfyUIAdapter._read_limited(
                _LimitedResponse(b"123", {"Content-Length": "not-a-number"}), 3,
            )
        limited = ComfyUIAdapter(
            f"http://127.0.0.1:{self.server.server_port}",
            max_response_bytes=10,
            max_download_bytes=3,
        )
        with self.assertRaisesRegex(RuntimeError, "comfy_response_too_large"):
            limited.history("p-1")
        with self.assertRaisesRegex(RuntimeError, "comfy_response_too_large"):
            limited.download("/view?filename=x.mp4&subfolder=&type=output")

    def test_run_to_content_addressed_artifact(self):
        with tempfile.TemporaryDirectory() as root:
            store = ArtifactStore(Path(root))
            result = self.adapter.run_to_artifact({"1": {"class_type": "SaveAnimatedWEBP", "inputs": {}}}, store)
            self.assertEqual(result["state"], "succeeded")
            self.assertEqual(store.get(result["artifact_ref"]), b"fake-bytes")

    def test_poll_timeout(self):
        class NeverDone(ComfyUIAdapter):
            def submit(self, workflow, client_id=None): return "never"
            def history(self, prompt_id): return {"status": {"completed": False}}
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(TimeoutError):
                NeverDone("http://127.0.0.1").run_to_artifact({}, ArtifactStore(Path(root)), max_polls=2)


if __name__ == "__main__": unittest.main()

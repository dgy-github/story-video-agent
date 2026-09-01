import json
import threading
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from story_video_agent import ComfyUIAdapter
from story_video_agent import ArtifactStore
from pathlib import Path


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass
    def do_POST(self):
        size = int(self.headers.get("Content-Length", 0)); self.server.last = json.loads(self.rfile.read(size) or b"{}")
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(json.dumps({"prompt_id": "p-1"} if self.path == "/prompt" else {}).encode())
    def do_GET(self):
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        if self.path == "/history/p-1":
            body = {"p-1": {"status": {"completed": True}, "outputs": {"9": {"gifs": [{"filename": "x.mp4", "subfolder": "", "type": "output"}]}}}}
            self.wfile.write(json.dumps(body).encode())
        else: self.wfile.write(b"fake-bytes")


class HttpAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _Handler); cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True); cls.thread.start()
        cls.adapter = ComfyUIAdapter(f"http://127.0.0.1:{cls.server.server_port}")
    @classmethod
    def tearDownClass(cls): cls.server.shutdown(); cls.thread.join()

    def test_comfy_submit_history_download_cancel(self):
        pid = self.adapter.submit({"3": {"class_type": "SaveVideo", "inputs": {}}}, client_id="c1")
        self.assertEqual(pid, "p-1"); self.assertEqual(self.server.last["client_id"], "c1")
        history = self.adapter.history(pid)
        path, _ = self.adapter.output_reference(history)
        self.assertEqual(self.adapter.download(path), b"fake-bytes")
        self.adapter.cancel(pid)

    def test_rejects_unsafe_download_path(self):
        with self.assertRaises(ValueError): self.adapter.download("/../secret")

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

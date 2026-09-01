import json, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from story_video_agent import DashScopeWanAdapter

class Handler(BaseHTTPRequestHandler):
    polls = 0; mode = "success"; last = None
    def log_message(self, *_): pass
    def do_POST(self):
        n=int(self.headers.get("Content-Length",0)); Handler.last=(self.path,self.headers, json.loads(self.rfile.read(n)))
        self.send_response(200); self.send_header("Content-Type","application/json"); self.end_headers(); self.wfile.write(b'{"output":{"task_id":"task-1"}}')
    def do_GET(self):
        Handler.polls += 1; mode=Handler.mode
        if mode == "success": payload={"output":{"task_status":"SUCCEEDED","video_url":"https://example.invalid/v.mp4"}}
        elif mode == "running": payload={"output":{"task_status":"RUNNING"}}
        elif mode == "failed": payload={"output":{"task_status":"FAILED","message":"bad"}}
        elif mode == "no_url": payload={"output":{"task_status":"SUCCEEDED"}}
        else: payload={"output":{"task_status":"MYSTERY"}}
        self.send_response(200); self.send_header("Content-Type","application/json"); self.end_headers(); self.wfile.write(json.dumps(payload).encode())
    def do_DELETE(self): self.send_response(200); self.end_headers()

class DashScopeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server=HTTPServer(("127.0.0.1",0),Handler); cls.thread=threading.Thread(target=cls.server.serve_forever,daemon=True); cls.thread.start()
        cls.url=f"http://127.0.0.1:{cls.server.server_port}"
    @classmethod
    def tearDownClass(cls): cls.server.shutdown(); cls.thread.join()
    def setUp(self): Handler.mode="success"; Handler.polls=0

    def test_request_matches_buglecat_wan_contract(self):
        adapter=DashScopeWanAdapter("fake-secret",base_url=self.url)
        result=adapter.generate("cat runs",duration_seconds=5,negative_prompt="blur")
        path,headers,body=Handler.last
        self.assertEqual(path,"/services/aigc/video-generation/video-synthesis")
        self.assertEqual(headers["X-DashScope-Async"],"enable")
        self.assertEqual(body["model"],"wan2.1-t2v-turbo")
        self.assertEqual(body["parameters"],{"size":"1280*720","duration":5,"prompt_extend":True})
        self.assertEqual(body["input"]["negative_prompt"],"blur")
        self.assertEqual(result["state"],"succeeded")

    def test_failure_cancel_timeout_and_unknown_fail_closed(self):
        adapter=DashScopeWanAdapter("fake",base_url=self.url,max_polls=2)
        Handler.mode="failed"; self.assertEqual(adapter.wait("t")["state"],"failed")
        Handler.mode="running"
        with self.assertRaises(TimeoutError): adapter.wait("t")
        Handler.mode="no_url"
        with self.assertRaises(RuntimeError): adapter.wait("t")
        Handler.mode="unknown"
        with self.assertRaises(RuntimeError): adapter.wait("t")
        with self.assertRaises(NotImplementedError): adapter.cancel("t")

    def test_invalid_inputs_and_missing_key_rejected(self):
        with self.assertRaises(ValueError): DashScopeWanAdapter("")
        adapter=DashScopeWanAdapter("fake",base_url=self.url)
        with self.assertRaises(ValueError): adapter.submit("",duration_seconds=5)
        with self.assertRaises(ValueError): adapter.submit("x",duration_seconds=11)

if __name__ == "__main__": unittest.main()

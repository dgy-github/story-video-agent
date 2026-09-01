import json, math, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import call, patch
from story_video_agent import DashScopeWanAdapter

class Handler(BaseHTTPRequestHandler):
    polls = 0; mode = "success"; modes = []; last = None; last_path = None
    def log_message(self, *_): pass
    def do_POST(self):
        n=int(self.headers.get("Content-Length",0)); Handler.last=(self.path,self.headers, json.loads(self.rfile.read(n)))
        self.send_response(200); self.send_header("Content-Type","application/json"); self.end_headers(); self.wfile.write(b'{"output":{"task_id":"task-1"}}')
    def do_GET(self):
        Handler.polls += 1; Handler.last_path = self.path
        mode = Handler.modes.pop(0) if Handler.modes else Handler.mode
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
    def setUp(self):
        Handler.mode = "success"; Handler.modes = []; Handler.polls = 0; Handler.last_path = None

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
        with patch("story_video_agent.dashscope.time.sleep") as sleep:
            with self.assertRaises(TimeoutError): adapter.wait("t")
        sleep.assert_called_once_with(15.0)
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
        for task_id in ("", " ", None):
            with self.subTest(task_id=task_id), self.assertRaises(ValueError):
                adapter.poll(task_id)
        for interval in (0, -1, True, math.nan, math.inf, "15"):
            with self.subTest(interval=interval), self.assertRaises(ValueError):
                DashScopeWanAdapter("fake", base_url=self.url,
                                    poll_interval_seconds=interval)
        for max_polls in (0, -1, True, "2"):
            with self.subTest(max_polls=max_polls), self.assertRaises(ValueError):
                DashScopeWanAdapter("fake", base_url=self.url, max_polls=max_polls)

    def test_wait_paces_nonterminal_polls_without_resubmitting(self):
        Handler.modes = ["running", "running", "success"]
        adapter = DashScopeWanAdapter("fake", base_url=self.url, max_polls=3,
                                      poll_interval_seconds=15)
        with patch("story_video_agent.dashscope.time.sleep") as sleep:
            result = adapter.wait("task-1")
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(Handler.polls, 3)
        self.assertEqual(sleep.call_args_list, [call(15.0), call(15.0)])

    def test_terminal_first_poll_and_last_retry_do_not_sleep(self):
        adapter = DashScopeWanAdapter("fake", base_url=self.url, max_polls=1,
                                      poll_interval_seconds=15)
        with patch("story_video_agent.dashscope.time.sleep") as sleep:
            self.assertEqual(adapter.wait("task-1")["state"], "succeeded")
        sleep.assert_not_called()

        Handler.mode = "running"
        with patch("story_video_agent.dashscope.time.sleep") as sleep:
            with self.assertRaises(TimeoutError):
                adapter.wait("task-1")
        sleep.assert_not_called()

    def test_poll_quotes_task_id_as_one_path_segment(self):
        adapter = DashScopeWanAdapter("fake", base_url=self.url)
        result = adapter.poll("task/1?retry#fragment")
        self.assertEqual(result["task_id"], "task/1?retry#fragment")
        self.assertEqual(Handler.last_path, "/tasks/task%2F1%3Fretry%23fragment")

if __name__ == "__main__": unittest.main()

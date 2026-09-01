import io, json, math, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import call, patch
from story_video_agent import DashScopeWanAdapter


class _LimitedResponse:
    def __init__(self, body: bytes, headers: dict[str, str] | None = None):
        self._body = io.BytesIO(body)
        self.headers = headers or {}

    def read(self, amount: int = -1) -> bytes:
        return self._body.read(amount)


class Handler(BaseHTTPRequestHandler):
    polls = 0; mode = "success"; modes = []; last = None; last_path = None; redirect_requests = 0
    def log_message(self, *_): pass
    def do_POST(self):
        n=int(self.headers.get("Content-Length",0)); Handler.last=(self.path,self.headers, json.loads(self.rfile.read(n)))
        self.send_response(200); self.send_header("Content-Type","application/json"); self.end_headers(); self.wfile.write(b'{"output":{"task_id":"task-1"}}')
    def do_GET(self):
        Handler.polls += 1; Handler.last_path = self.path
        mode = Handler.modes.pop(0) if Handler.modes else Handler.mode
        if self.path == "/redirected":
            Handler.redirect_requests += 1
            payload={"output":{"task_status":"SUCCEEDED","video_url":"https://example.invalid/v.mp4"}}
            self.send_response(200); self.send_header("Content-Type","application/json"); self.end_headers(); self.wfile.write(json.dumps(payload).encode()); return
        if mode == "redirect":
            self.send_response(302); self.send_header("Location", "/redirected"); self.end_headers(); return
        if mode == "error_large":
            self.send_response(400); self.send_header("Content-Type","application/json"); self.end_headers(); self.wfile.write(b"1234"); return
        if mode == "success": payload={"output":{"task_status":"SUCCEEDED","video_url":"https://example.invalid/v.mp4"}}
        elif mode == "running": payload={"output":{"task_status":"RUNNING"}}
        elif mode == "failed": payload={"output":{"task_status":"FAILED","message":"bad"}}
        elif mode == "no_url": payload={"output":{"task_status":"SUCCEEDED"}}
        elif mode == "invalid_output": payload={"output":[]}
        elif mode == "invalid_results": payload={"output":{"task_status":"RUNNING","results":{}}}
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
        Handler.mode = "success"; Handler.modes = []; Handler.polls = 0; Handler.last_path = None; Handler.redirect_requests = 0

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
        for kwargs in (
            {"duration_seconds": True}, {"duration_seconds": 1.5},
            {"size": ""}, {"model": ""}, {"negative_prompt": 1},
        ):
            with self.subTest(submit_kwargs=kwargs), self.assertRaises(ValueError):
                adapter.submit("x", **kwargs)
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
        for kwargs in (
            {"base_url": "dashscope.aliyuncs.com/api/v1"},
            {"base_url": "ftp://dashscope.aliyuncs.com/api/v1"},
            {"base_url": "https://user:pass@dashscope.aliyuncs.com/api/v1"},
            {"base_url": "https://dashscope.aliyuncs.com/api/v1?tenant=one"},
            {"base_url": "https://dashscope.aliyuncs.com:invalid/api/v1"},
            {"base_url": "http://["},
            {"timeout": 0}, {"timeout": math.nan}, {"timeout": True},
            {"max_response_bytes": 0}, {"max_response_bytes": True},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                DashScopeWanAdapter("fake", **kwargs)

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

    def test_response_limits_and_malformed_provider_payloads_fail_closed(self):
        with self.assertRaisesRegex(RuntimeError, "dashscope_response_too_large"):
            DashScopeWanAdapter._read_limited(_LimitedResponse(b"1234"), 3)
        with self.assertRaisesRegex(RuntimeError, "dashscope_response_too_large"):
            DashScopeWanAdapter._read_limited(
                _LimitedResponse(b"123", {"Content-Length": "4"}), 3,
            )
        with self.assertRaisesRegex(RuntimeError, "dashscope_invalid_content_length"):
            DashScopeWanAdapter._read_limited(
                _LimitedResponse(b"123", {"Content-Length": "not-a-number"}), 3,
            )
        adapter = DashScopeWanAdapter("fake", base_url=self.url, max_response_bytes=3)
        with self.assertRaisesRegex(RuntimeError, "dashscope_response_too_large"):
            adapter.poll("task-1")
        Handler.mode = "error_large"
        with self.assertRaisesRegex(RuntimeError, "dashscope_response_too_large"):
            adapter.poll("task-1")

        adapter = DashScopeWanAdapter("fake", base_url=self.url)
        with self.assertRaisesRegex(RuntimeError, "not valid JSON"):
            adapter._decode_response(_LimitedResponse(b"not-json"))
        with self.assertRaisesRegex(RuntimeError, "must be an object"):
            adapter._decode_response(_LimitedResponse(b"[]"))
        Handler.mode = "invalid_output"
        with self.assertRaisesRegex(RuntimeError, "missing output object"):
            adapter.poll("task-1")
        Handler.mode = "invalid_results"
        with self.assertRaisesRegex(RuntimeError, "invalid results"):
            adapter.poll("task-1")

    def test_bearer_requests_refuse_redirects(self):
        Handler.mode = "redirect"
        adapter = DashScopeWanAdapter("fake", base_url=self.url)
        with self.assertRaisesRegex(RuntimeError, "DashScope HTTP 302"):
            adapter.poll("task-1")
        self.assertEqual(Handler.redirect_requests, 0)

if __name__ == "__main__": unittest.main()

import json
import unittest
from pathlib import Path
import jsonschema
from story_video_agent import VideoPromptWorkflow
from story_video_agent.rust_bridge import append_generation_request, normalize_gateway_task_status

class RustBridgeTests(unittest.TestCase):
    def test_generation_request_matches_capability_contract(self):
        request = VideoPromptWorkflow("p1").build_request("artifact://sha256/" + "a"*64, ["s1"], {})
        envelope = append_generation_request(request)
        schema = json.loads((Path(__file__).parents[1]/"contracts/media-agent/media-project-capability-v1.json").read_text())
        jsonschema.Draft202012Validator(schema).validate(envelope)
        self.assertEqual(envelope["record"]["request_id"], request["request_id"])

    def test_async_gateway_status_fails_closed(self):
        self.assertEqual(normalize_gateway_task_status({"schema":"media-gateway-task-status/v1","status":"running"})["status"], "running")
        with self.assertRaises(ValueError): normalize_gateway_task_status({"schema":"media-gateway-task-status/v1","status":"succeeded"})
        with self.assertRaises(ValueError): normalize_gateway_task_status({"schema":"media-gateway-task-status/v1","status":"mystery"})

if __name__ == "__main__": unittest.main()

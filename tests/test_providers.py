import json
import unittest
from pathlib import Path
import jsonschema
from story_video_agent import build_provider_intent, map_provider_status, map_provider_error

class ProviderAdapterTests(unittest.TestCase):
    @staticmethod
    def validator(name):
        path = Path(__file__).parents[1] / "contracts/media-agent" / name
        return jsonschema.Draft202012Validator(json.loads(path.read_text(encoding="utf-8")))

    def test_supported_routes_and_fail_closed(self):
        self.assertEqual(build_provider_intent("aliyun", "wan", "create", {"x": 1})["operation"], "create")
        with self.assertRaises(ValueError): build_provider_intent("unknown", "wan", "create", {})

    def test_status_mapping_rejects_unknown(self):
        self.assertEqual(map_provider_status("processing")["state"], "running")
        with self.assertRaises(ValueError): map_provider_status("mystery")

    def test_error_mapping_is_retry_conservative(self):
        self.assertTrue(map_provider_error("429")["retryable"])
        self.assertFalse(map_provider_error("401")["retryable"])

    def test_fake_http_results_conform_to_contracts(self):
        self.validator("provider-status-v1.json").validate(
            map_provider_status("success", provider_task_id="task-1", artifact_ref="artifact://sha256/" + "a" * 64))
        self.validator("provider-error-v1.json").validate(map_provider_error("504", "timeout"))
        self.validator("provider-adapter-v1.json").validate(
            build_provider_intent("kling", "kling-video", "create", {"prompt": "fake"}))

    def test_contracts_reject_extra_fields(self):
        with self.assertRaises(jsonschema.ValidationError):
            self.validator("provider-error-v1.json").validate(
                {"code": "unknown", "retryable": False, "credential": "must-not-leak"})

if __name__ == "__main__": unittest.main()

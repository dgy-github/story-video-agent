import os
import unittest
from unittest.mock import patch
from story_video_agent.dashscope import DashScopeWanAdapter

class DashScopeEnvironmentTests(unittest.TestCase):
    def test_workspace_key_precedes_legacy_api_key_without_logging_value(self):
        with patch.dict(os.environ, {"DASHSCOPE_WORKSPACE_KEY": "workspace-secret",
                                     "DASHSCOPE_API_KEY": "api-secret",
                                     "NANOCODEX_VL_API_KEY": "legacy-secret"}):
            adapter = DashScopeWanAdapter.from_environment(
                poll_interval_seconds=12.5, max_response_bytes=1234,
            )
            self.assertEqual(adapter._api_key, "workspace-secret")
            self.assertEqual(adapter.poll_interval_seconds, 12.5)
            self.assertEqual(adapter.max_response_bytes, 1234)

    def test_legacy_environment_fallback_and_missing_key(self):
        with patch.dict(os.environ, {"DASHSCOPE_WORKSPACE_KEY": "", "DASHSCOPE_API_KEY": "api-secret",
                                     "NANOCODEX_VL_API_KEY": "legacy-secret"}):
            self.assertEqual(DashScopeWanAdapter.from_environment()._api_key, "api-secret")
        with patch.dict(os.environ, {"DASHSCOPE_WORKSPACE_KEY": "", "DASHSCOPE_API_KEY": "", "NANOCODEX_VL_API_KEY": ""}):
            with self.assertRaises(ValueError): DashScopeWanAdapter.from_environment()

if __name__ == "__main__": unittest.main()

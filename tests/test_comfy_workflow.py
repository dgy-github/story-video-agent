import unittest
from story_video_agent import build_video_workflow

class ComfyWorkflowTests(unittest.TestCase):
    def test_builds_api_graph_with_safe_inputs(self):
        graph = build_video_workflow(prompt="a hero walks", image_filename="input.png", frames=8)
        self.assertEqual(graph["1"]["inputs"]["text"], "a hero walks")
        self.assertEqual(graph["0"]["class_type"], "LoadImage")
        self.assertEqual(graph["3"]["inputs"]["batch_size"], 8)

    def test_rejects_unsafe_or_unbounded_inputs(self):
        for kwargs in ({"prompt": ""}, {"prompt": "x", "frames": 0},
                       {"prompt": "x", "image_filename": "../secret.png"}):
            with self.assertRaises(ValueError): build_video_workflow(**kwargs)

if __name__ == "__main__": unittest.main()

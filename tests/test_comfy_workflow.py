import unittest
from story_video_agent import build_video_workflow, build_minimax_h3_workflow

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

    def test_builds_minimax_h3_turbo_graph(self):
        graph = build_minimax_h3_workflow(prompt="a red ball bounces", seed=42)
        self.assertEqual(graph["5"]["class_type"], "MiniMaxH3ImageToVideo")
        self.assertEqual(graph["5"]["inputs"]["length"], 124)
        self.assertEqual(graph["8"]["inputs"]["steps"], 8)
        self.assertEqual(graph["8"]["inputs"]["model"], ["15", 0])
        self.assertEqual(graph["14"]["inputs"]["filename_prefix"], "video/MiniMax_H3")

    def test_builds_minimax_h3_non_turbo_graph(self):
        graph = build_minimax_h3_workflow(prompt="x", turbo=False)
        self.assertNotIn("15", graph)
        self.assertEqual(graph["8"]["inputs"]["steps"], 20)
        self.assertEqual(graph["9"]["inputs"]["model"], ["1", 0])

    def test_minimax_h3_validates_inputs(self):
        for kwargs in ({"prompt": ""}, {"prompt": "x", "length": 0},
                       {"prompt": "x", "turbo": 1}, {"prompt": "x", "seed": -1}):
            with self.assertRaises(ValueError):
                build_minimax_h3_workflow(**kwargs)

if __name__ == "__main__": unittest.main()

import unittest
from copy import deepcopy
from story_video_agent.skeleton import JOINTS, reference_keyframes, sample_trajectory, compare_trajectories

class SkeletonTrajectoryTests(unittest.TestCase):
    def test_all_classic_references_cover_five_seconds_and_all_joints(self):
        for action_id in ("turn_and_leave_v1", "walk_three_steps_stop_v1", "sit_down_v1", "pick_up_object_v1", "hand_over_object_v1"):
            frames=reference_keyframes(action_id)
            self.assertEqual(frames[0]["time_seconds"],0); self.assertEqual(frames[-1]["time_seconds"],5)
            self.assertEqual(set(frames[0]["joints"]),set(JOINTS))

    def test_linear_interpolation_preserves_endpoints(self):
        frames=reference_keyframes("walk_three_steps_stop_v1")
        samples=sample_trajectory(frames,[0,2.05,5])
        self.assertEqual(samples[0],frames[0]["joints"]); self.assertEqual(samples[-1],frames[-1]["joints"])
        self.assertGreater(samples[1]["head"][0],samples[0]["head"][0])

    def test_comparison_detects_motion_drift(self):
        reference=reference_keyframes("turn_and_leave_v1")
        self.assertTrue(compare_trajectories(reference,deepcopy(reference))["passed"])
        observed=deepcopy(reference)
        for frame in observed:
            frame["joints"]={joint:(x+1,y) for joint,(x,y) in frame["joints"].items()}
        result=compare_trajectories(reference,observed)
        self.assertFalse(result["passed"]); self.assertAlmostEqual(result["mean_joint_error"],1)

    def test_sampling_rejects_out_of_range_time(self):
        with self.assertRaises(ValueError): sample_trajectory(reference_keyframes("sit_down_v1"),[-.1])

    def test_detects_mirror_and_missing_event_sequence(self):
        reference=reference_keyframes("walk_three_steps_stop_v1"); observed=deepcopy(reference)
        origin=observed[0]["joints"]["hip_r"][0]
        for frame in observed:
            frame["joints"]={joint:(origin-(x-origin),y) for joint,(x,y) in frame["joints"].items()}
        observed.pop(2)
        violations=compare_trajectories(reference[:len(observed)],observed)["violations"]
        self.assertIn("mirrored_direction",violations); self.assertIn("missing_phase",violations)

if __name__ == "__main__": unittest.main()

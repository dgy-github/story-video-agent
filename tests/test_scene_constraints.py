import copy
import json
import unittest
from pathlib import Path

import jsonschema
from story_video_agent.scene_constraints import *

class SceneConstraintTests(unittest.TestCase):
    def test_camera_and_actor_motion_are_separated(self):
        result=separate_camera_and_actor([{"x":1,"y":0}],[{"x":2,"y":1}])
        self.assertEqual(result["world_track"],[{"x":3,"y":1}])
        with self.assertRaises(ValueError):
            separate_camera_and_actor(
                [{"x": 0, "y": 0, "time_seconds": 1}, {"x": 1, "y": 0, "time_seconds": 1}],
                [{"x": 0, "y": 0, "time_seconds": 1}, {"x": 1, "y": 0, "time_seconds": 1}],
            )

    def test_ownership_state_machine_and_invalid_release(self):
        events=[{"object_id":"cup","actor":"A","event":"contact"},{"object_id":"cup","actor":"A","event":"grasp"},{"object_id":"cup","actor":"B","event":"transfer"}]
        self.assertEqual(validate_ownership_events(events)["objects"]["cup"]["owner"],"B")
        with self.assertRaises(ValueError): validate_ownership_events([{"object_id":"cup","actor":"A","event":"release"}])

    def test_causality_identity_and_continuity_failures(self):
        causality=assess_interaction_causality([{"event_id":"push","time_seconds":1},{"response_to":"other","time_seconds":2}])
        self.assertFalse(causality["passed"])
        identity=validate_occlusion_identity([{"people":[{"id":"A"}]},{"people":[{"id":"A","identity_confidence":.2}]}])
        self.assertIn("identity_swap_risk",identity["violations"])
        continuity=validate_cross_shot_continuity({"facing_direction":"right","carried_objects":["cup"]},{"facing_direction":"left","carried_objects":[]})
        self.assertFalse(continuity["passed"])

    def test_face_and_dialogue_timeline(self):
        self.assertTrue(validate_dialogue_timeline([{"speaker":"A","start_seconds":0,"end_seconds":2}])["passed"])
        self.assertTrue(validate_face_timeline([{"kind":"gaze","time_seconds":.5},{"kind":"blink","time_seconds":1}])["passed"])
        self.assertFalse(validate_face_timeline([{"kind":"blink","time_seconds":6}])["passed"])

    def test_full_bundle_contains_all_six_constraint_groups(self):
        bundle=build_scene_control_bundle(camera=[{"x":0,"y":0}],actor=[{"x":0,"y":0}],ownership_events=[],interaction_events=[],occlusion_track=[],previous_shot={},current_shot={},dialogue_events=[],face_events=[])
        self.assertEqual(bundle["schema"],"scene-control-bundle/v1")
        self.assertEqual(set(bundle)-{"schema"},{"camera_actor","ownership","interaction","occlusion","continuity","dialogue"})

    def test_bundle_validator_checks_world_track_and_status_groups(self):
        bundle = build_scene_control_bundle(camera=[{"x": 1, "y": 0}], actor=[{"x": 2, "y": 1}],
                                            ownership_events=[], interaction_events=[], occlusion_track=[],
                                            previous_shot={}, current_shot={}, dialogue_events=[], face_events=[])
        self.assertEqual(validate_scene_control_bundle(bundle)["schema"], "scene-control-bundle/v1")
        bundle["camera_actor"]["world_track"][0]["x"] = 0
        with self.assertRaises(ValueError): validate_scene_control_bundle(bundle)

    def test_evidence_aware_bundle_requires_explicit_applicability(self):
        provenance = {
            name: {"source": source, "confidence": .9, "sample_count": count}
            for name, source, count in (
                ("pose", "mediapipe", 2), ("objects", "yolo", 0),
                ("occlusion", "bytetrack", 0), ("face", "insightface", 0),
                ("asr", "whisper", 0),
            )
        }
        provenance["pose"]["evidence_refs"] = [{"artifact_ref": "artifact://sha256/" + "a" * 64,
                                                   "start_seconds": 0, "end_seconds": 1,
                                                   "story_span": "scene:1"}]
        requirements = {
            "camera_actor": "required", "ownership": "not_applicable",
            "interaction": "not_applicable", "occlusion": "not_applicable",
            "continuity": "required", "dialogue": "not_applicable", "face": "not_applicable",
        }
        bundle = build_scene_control_bundle(
            camera=[{"x": 0, "y": 0}], actor=[{"x": 0, "y": 0}], ownership_events=[],
            interaction_events=[], occlusion_track=[], previous_shot={"facing_direction": "right", "evidence_refs": [{"artifact_ref": "artifact://sha256/" + "a" * 64, "start_seconds": 0, "end_seconds": 1}]},
            current_shot={"facing_direction": "right", "evidence_refs": [{"artifact_ref": "artifact://sha256/" + "a" * 64, "start_seconds": 0, "end_seconds": 1}]}, dialogue_events=[], face_events=[],
            observation_provenance=provenance, requirements=requirements,
        )
        self.assertEqual(bundle["schema"], "scene-control-bundle/v2")
        self.assertTrue(assess_scene_control(bundle)["passed"])
        schema = json.loads((Path(__file__).parents[1] / "contracts/media-agent/scene-control-bundle-v2.json").read_text(encoding="utf-8"))
        validator = jsonschema.Draft202012Validator(schema)
        validator.validate(bundle)
        malformed = copy.deepcopy(bundle)
        malformed["evidence"]["ownership"]["required"] = True
        with self.assertRaises(jsonschema.ValidationError):
            validator.validate(malformed)
        malformed = copy.deepcopy(bundle)
        malformed["evidence"]["ownership"]["status"] = "satisfied"
        malformed["evidence"]["ownership"]["reason"] = "evidence_validated"
        with self.assertRaises(jsonschema.ValidationError):
            validator.validate(malformed)
        malformed = copy.deepcopy(bundle)
        malformed["evidence"]["ownership"]["reason"] = "evidence_validated"
        with self.assertRaises(jsonschema.ValidationError):
            validator.validate(malformed)
        malformed = copy.deepcopy(bundle)
        malformed["ownership"]["passed"] = False
        with self.assertRaises(jsonschema.ValidationError):
            validator.validate(malformed)
        malformed = copy.deepcopy(bundle)
        malformed["observation_provenance"].pop("asr")
        with self.assertRaises(jsonschema.ValidationError):
            validator.validate(malformed)
        for field in ("source", "confidence", "sample_count"):
            malformed = copy.deepcopy(bundle)
            malformed["observation_provenance"]["pose"].pop(field)
            with self.assertRaises(ValueError):
                validate_scene_control_bundle_v2(malformed)
        broken = copy.deepcopy(bundle)
        broken["evidence"]["camera_actor"]["status"] = "insufficient_evidence"
        broken["evidence"]["camera_actor"]["reason"] = "required_evidence_missing"
        with self.assertRaises(ValueError): validate_scene_control_bundle_v2(broken)

    def test_required_empty_constraint_is_not_a_pass(self):
        provenance = {
            name: {"source": source, "confidence": .9, "sample_count": count}
            for name, source, count in (
                ("pose", "mediapipe", 1), ("objects", "yolo", 0),
                ("occlusion", "bytetrack", 0), ("face", "insightface", 0),
                ("asr", "whisper", 0),
            )
        }
        provenance["pose"]["evidence_refs"] = [{"artifact_ref": "artifact://sha256/" + "a" * 64,
                                                   "start_seconds": 0, "end_seconds": 1}]
        requirements = {name: "required" for name in SCENE_REQUIREMENT_GROUPS}
        bundle = build_scene_control_bundle(
            camera=[{"x": 0, "y": 0}], actor=[{"x": 0, "y": 0}], ownership_events=[],
            interaction_events=[], occlusion_track=[], previous_shot={}, current_shot={},
            dialogue_events=[], face_events=[], observation_provenance=provenance,
            requirements=requirements,
        )
        self.assertEqual(bundle["evidence"]["ownership"]["status"], "insufficient_evidence")
        self.assertFalse(assess_scene_control(bundle)["passed"])

if __name__ == "__main__": unittest.main()

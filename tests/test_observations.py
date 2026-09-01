import unittest
from story_video_agent.observations import *
from story_video_agent.scene_constraints import assess_scene_control

REQUIRED_SCENE = {
    "camera_actor": "required", "ownership": "not_applicable",
    "interaction": "not_applicable", "occlusion": "not_applicable",
    "continuity": "required", "dialogue": "not_applicable", "face": "not_applicable",
}

def payload(kind, source, data, *, refs=True):
    result = {"schema": f"{kind}-observation/v1", "source": source, "confidence": .9, "data": data}
    if refs:
        result["evidence_refs"] = [{"artifact_ref": "artifact://sha256/" + "a" * 64,
                                    "start_seconds": 0, "end_seconds": 1,
                                    "story_span": "scene:1"}]
    return result

class ObservationTests(unittest.TestCase):
    def test_normalizes_all_real_model_inputs_with_provenance(self):
        result = observations_to_scene_inputs(
            pose=payload("pose", "mediapipe", [{"time_seconds": 0, "joints": {"head": [0, 0]}}]),
            objects=payload("object", "yolo", [{"object_id": "cup", "label": "cup"}]),
            occlusion=payload("occlusion", "bytetrack", [{"people": []}]),
            face=payload("face", "insightface", [{"time_seconds": 1, "kind": "blink"}]),
            asr=payload("asr", "whisper", [{"start_seconds": 0, "end_seconds": 1, "speaker": "A", "text": "hi"}]),)
        self.assertEqual(result["pose"]["source"], "mediapipe"); self.assertEqual(result["asr"]["source"], "whisper")

    def test_rejects_malformed_or_unknown_observations(self):
        with self.assertRaises(ValueError): normalize_pose_observation({"schema":"pose-observation/v1","source":"foo","data":[]})
        with self.assertRaises(ValueError): normalize_pose_observation(payload("pose", "yolo", []))
        with self.assertRaises(ValueError): normalize_object_observation(payload("object", "yolo", [{"label":"cup"}]))
        with self.assertRaises(ValueError): normalize_asr_observation(payload("asr", "whisper", [{"start_seconds":2,"end_seconds":1}]))
        with self.assertRaises(ValueError):
            normalize_pose_observation(payload("pose", "mediapipe", [], refs=False) | {
                "evidence_refs": [{"artifact_ref": "artifact://sha256/" + "A" * 64,
                                   "start_seconds": 0, "end_seconds": 1}]
            })

    def test_converts_detector_payloads_to_scene_bundle_with_provenance(self):
        result = observations_to_scene_bundle(
            pose=payload("pose", "mediapipe", [
                {"time_seconds": 0, "camera": [1, 0], "joints": {"hip_l": [0, 0], "hip_r": [.2, 0]}},
                {"time_seconds": 1, "camera": [1.2, 0], "joints": {"hip_l": [.5, 0], "hip_r": [.7, 0]}},
            ]),
            objects=payload("object", "yolo", [{"object_id": "cup", "events": [
                {"object_id": "cup", "actor": "A", "event": "contact"},
                {"object_id": "cup", "actor": "A", "event": "grasp"},
            ]}]),
            occlusion=payload("occlusion", "bytetrack", [{"people": [{"id": "A", "identity_confidence": .9}]}]),
            face=payload("face", "insightface", [{"time_seconds": .2, "kind": "gaze"}]),
            asr=payload("asr", "whisper", [{"start_seconds": 0, "end_seconds": 1, "speaker": "A", "text": "hi"}]),
            previous_shot={"facing_direction": "right", "evidence_refs": [{"artifact_ref": "artifact://sha256/" + "a" * 64, "start_seconds": 0, "end_seconds": 1}]},
            current_shot={"facing_direction": "right", "evidence_refs": [{"artifact_ref": "artifact://sha256/" + "a" * 64, "start_seconds": 0, "end_seconds": 1}]},
            scene_requirements=REQUIRED_SCENE,
        )
        self.assertEqual(result["schema"], "scene-control-bundle/v2")
        self.assertEqual(result["camera_actor"]["world_track"][0], {"x": 1.1, "y": 0.0, "time_seconds": 0.0})
        self.assertTrue(result["ownership"]["objects"]["cup"]["attached"])
        self.assertEqual(result["observation_provenance"]["pose"]["source"], "mediapipe")
        self.assertEqual(len(result["observation_provenance"]["pose"]["evidence_refs"]), 1)

    def test_empty_required_detector_payload_is_insufficient_evidence(self):
        requirements = dict(REQUIRED_SCENE, ownership="required")
        result = observations_to_scene_bundle(
            pose=payload("pose", "mediapipe", [{"time_seconds": 0, "joints": {"head": [0, 0]}}]),
            objects=payload("object", "yolo", []),
            occlusion=payload("occlusion", "bytetrack", []), face=payload("face", "insightface", []),
            asr=payload("asr", "whisper", []), scene_requirements=requirements,
        )
        self.assertEqual(result["evidence"]["ownership"]["status"], "insufficient_evidence")
        self.assertFalse(assess_scene_control(result)["passed"])

    def test_raw_observations_require_an_applicability_manifest(self):
        with self.assertRaises(ValueError):
            observations_to_scene_bundle(
                pose=payload("pose", "mediapipe", [{"time_seconds": 0, "joints": {"head": [0, 0]}}]),
                objects=payload("object", "yolo", []), occlusion=payload("occlusion", "bytetrack", []),
                face=payload("face", "insightface", []), asr=payload("asr", "whisper", []),
            )

    def test_required_evidence_without_content_reference_is_insufficient(self):
        requirements = dict(REQUIRED_SCENE)
        result = observations_to_scene_bundle(
            pose=payload("pose", "mediapipe", [{"time_seconds": 0, "joints": {"head": [0, 0]}}], refs=False),
            objects=payload("object", "yolo", [], refs=False),
            occlusion=payload("occlusion", "bytetrack", [], refs=False),
            face=payload("face", "insightface", [], refs=False), asr=payload("asr", "whisper", [], refs=False),
            previous_shot={"facing_direction": "right"}, current_shot={"facing_direction": "right"},
            scene_requirements=requirements,
        )
        self.assertEqual(result["evidence"]["camera_actor"]["status"], "insufficient_evidence")

    def test_scene_conversion_rejects_pose_without_timed_root_track(self):
        with self.assertRaises(ValueError):
            observations_to_scene_bundle(
                pose=payload("pose", "mediapipe", [{"joints": {"head": [0, 0]}}]),
                objects=payload("object", "yolo", []), occlusion=payload("occlusion", "bytetrack", []),
                face=payload("face", "insightface", []), asr=payload("asr", "whisper", []),
            )

if __name__ == "__main__": unittest.main()

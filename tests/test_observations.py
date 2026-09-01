import unittest
from story_video_agent.observations import *

def payload(kind, source, data): return {"schema": f"{kind}-observation/v1", "source": source, "confidence": .9, "data": data}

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
            previous_shot={"facing_direction": "right"}, current_shot={"facing_direction": "right"},
        )
        self.assertEqual(result["camera_actor"]["world_track"][0], {"x": 1.1, "y": 0.0, "time_seconds": 0.0})
        self.assertTrue(result["ownership"]["objects"]["cup"]["attached"])
        self.assertEqual(result["observation_provenance"]["pose"],
                         {"source": "mediapipe", "confidence": .9, "sample_count": 2})

    def test_scene_conversion_rejects_pose_without_timed_root_track(self):
        with self.assertRaises(ValueError):
            observations_to_scene_bundle(
                pose=payload("pose", "mediapipe", [{"joints": {"head": [0, 0]}}]),
                objects=payload("object", "yolo", []), occlusion=payload("occlusion", "bytetrack", []),
                face=payload("face", "insightface", []), asr=payload("asr", "whisper", []),
            )

if __name__ == "__main__": unittest.main()

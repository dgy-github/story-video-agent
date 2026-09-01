import copy
import json
from pathlib import Path
import unittest

import jsonschema

from story_video_agent.motion_track import (
    DEFAULT_COORDINATE_SPACE,
    DEFAULT_RESAMPLING,
    build_motion_track,
    validate_motion_track,
)


REF = "artifact://sha256/" + "a" * 64
SOURCE_TIMING = {
    "start_seconds": 10.0,
    "end_seconds": 15.0,
    "frame_rate": 24.0,
    "frame_count": 120,
}
RENDER_TIMING = {
    "start_seconds": 0.0,
    "end_seconds": 5.0,
    "frame_rate": 24.0,
    "frame_count": 120,
}


def samples(*, x_offset=0.0):
    values = [
        (0, 0.25 + x_offset, 0.50, 0.95, 0.90),
        (48, 0.50 + x_offset, 0.45, 0.60, 0.80),
        (96, 0.75 + x_offset, 0.40, 0.10, 0.70),
    ]
    return [
        {
            "source_time_seconds": SOURCE_TIMING["start_seconds"] + frame / SOURCE_TIMING["frame_rate"],
            "render_time_seconds": RENDER_TIMING["start_seconds"] + frame / RENDER_TIMING["frame_rate"],
            "source_frame": frame,
            "render_frame": frame,
            "x": x,
            "y": y,
            "visibility": visibility,
            "confidence": confidence,
        }
        for frame, x, y, visibility, confidence in values
    ]


def quality(values):
    return {
        "sample_count": len(values),
        "visible_sample_count": sum(sample["visibility"] >= 0.5 for sample in values),
        "mean_confidence": sum(sample["confidence"] for sample in values) / len(values),
        "minimum_confidence": min(sample["confidence"] for sample in values),
    }


def track(track_id, kind, subject_id, *, joint_name=None, x_offset=0.0):
    values = samples(x_offset=x_offset)
    result = {
        "track_id": track_id,
        "kind": kind,
        "subject_id": subject_id,
        "samples": values,
        "quality": quality(values),
    }
    if joint_name is not None:
        result["joint_name"] = joint_name
    return result


def valid_tracks():
    return [
        track("actor:alice:left_wrist", "actor_joint", "actor:alice", joint_name="left_wrist"),
        track("object:cup", "object", "object:cup", x_offset=0.05),
        track("camera:main", "camera", "camera:main", x_offset=-0.05),
    ]


def valid_motion_track():
    return build_motion_track(
        source_artifact_ref=REF,
        source_sha256="a" * 64,
        source_timing=SOURCE_TIMING,
        render_timing=RENDER_TIMING,
        tracks=valid_tracks(),
        extractor_name="mediapipe-pose",
        extractor_version="0.10.14",
    )


class MotionTrackTests(unittest.TestCase):
    def test_builder_supports_actor_object_camera_and_schema(self):
        result = valid_motion_track()
        self.assertEqual(result["schema"], "motion-track/v1")
        self.assertEqual(result["coordinate_space"], DEFAULT_COORDINATE_SPACE)
        self.assertEqual(result["resampling"], DEFAULT_RESAMPLING)
        self.assertEqual(
            [entry["kind"] for entry in result["tracks"]],
            ["actor_joint", "object", "camera"],
        )
        schema = json.loads(
            (Path(__file__).parents[1] / "contracts/media-agent/motion-track-v1.json").read_text(
                encoding="utf-8"
            )
        )
        jsonschema.Draft202012Validator.check_schema(schema)
        jsonschema.Draft202012Validator(schema).validate(result)

    def test_validator_returns_a_copy_and_requires_digest_binding(self):
        result = valid_motion_track()
        checked = validate_motion_track(result)
        self.assertEqual(checked, result)
        result["tracks"][0]["samples"][0]["x"] = 0.99
        self.assertNotEqual(checked["tracks"][0]["samples"][0]["x"], 0.99)

        bad_digest = valid_motion_track()
        bad_digest["source"]["sha256"] = "b" * 64
        with self.assertRaises(ValueError):
            validate_motion_track(bad_digest)

    def test_rejects_unknown_fields_and_invalid_coordinate_space(self):
        result = valid_motion_track()
        result["unexpected"] = True
        with self.assertRaises(ValueError):
            validate_motion_track(result)

        result = valid_motion_track()
        result["coordinate_space"]["y_axis"] = "up"
        with self.assertRaises(ValueError):
            validate_motion_track(result)

        result = valid_motion_track()
        result["resampling"]["method"] = "nearest"
        with self.assertRaises(ValueError):
            validate_motion_track(result)

        result = valid_motion_track()
        del result["resampling"]
        with self.assertRaises(ValueError):
            validate_motion_track(result)

    def test_rejects_duplicate_track_ids_and_wrong_kind_shape(self):
        result = valid_motion_track()
        result["tracks"][1]["track_id"] = result["tracks"][0]["track_id"]
        with self.assertRaises(ValueError):
            validate_motion_track(result)

        result = valid_motion_track()
        result["tracks"][1]["joint_name"] = "not_allowed"
        with self.assertRaises(ValueError):
            validate_motion_track(result)

        result = valid_motion_track()
        del result["tracks"][0]["joint_name"]
        with self.assertRaises(ValueError):
            validate_motion_track(result)

    def test_rejects_non_monotonic_or_out_of_range_times(self):
        result = valid_motion_track()
        result["tracks"][0]["samples"][1]["source_time_seconds"] = result["tracks"][0]["samples"][0]["source_time_seconds"]
        with self.assertRaises(ValueError):
            validate_motion_track(result)

        result = valid_motion_track()
        result["tracks"][0]["samples"][2]["render_time_seconds"] = RENDER_TIMING["end_seconds"]
        with self.assertRaises(ValueError):
            validate_motion_track(result)

    def test_rejects_bad_frame_and_temporal_mapping(self):
        result = valid_motion_track()
        result["tracks"][0]["samples"][1]["source_frame"] = 3
        with self.assertRaises(ValueError):
            validate_motion_track(result)

        result = valid_motion_track()
        result["tracks"][0]["samples"][1]["render_time_seconds"] = 1.0
        with self.assertRaises(ValueError):
            validate_motion_track(result)

        result = valid_motion_track()
        result["render"]["end_seconds"] = 7.0
        result["render"]["frame_count"] = 168
        with self.assertRaises(ValueError):
            validate_motion_track(result)

    def test_rejects_inconsistent_timing_and_quality_summary(self):
        result = valid_motion_track()
        result["source"]["frame_count"] = 12
        with self.assertRaises(ValueError):
            validate_motion_track(result)

        result = valid_motion_track()
        result["tracks"][0]["quality"]["mean_confidence"] = 0.99
        with self.assertRaises(ValueError):
            validate_motion_track(result)

        result = valid_motion_track()
        result["tracks"][0]["quality"]["visible_sample_count"] = 3
        with self.assertRaises(ValueError):
            validate_motion_track(result)

    def test_builder_rejects_bad_input_without_mutating_callers_tracks(self):
        entries = valid_tracks()
        original = copy.deepcopy(entries)
        with self.assertRaises(ValueError):
            build_motion_track(
                source_artifact_ref=REF,
                source_sha256="a" * 64,
                source_timing=SOURCE_TIMING,
                render_timing=RENDER_TIMING,
                tracks=entries,
                extractor_name=" ",
                extractor_version="0.10.14",
            )
        self.assertEqual(entries, original)


if __name__ == "__main__":
    unittest.main()

import copy
import json
from pathlib import Path
import unittest

import jsonschema
from referencing import Registry, Resource

from story_video_agent import (
    VideoPromptWorkflow,
    admission_from_scene_control,
    build_generation_admission,
    quality_to_admission_factor,
    validate_generation_admission,
)
from story_video_agent.scene_constraints import build_scene_control_bundle


REF = "artifact://sha256/" + "a" * 64
FACTORS = (
    "evidence_available", "evidence_used", "generation_valid",
    "should_stop_or_escalate", "policy_followed",
)


def observations(*, applicable=()):
    return {factor: ([f"trace://rat-lite/{factor}"] if factor in applicable else [])
            for factor in FACTORS}


class AdmissionTests(unittest.TestCase):
    @staticmethod
    def schema_validator(name="generation-admission-v1.json"):
        contracts = Path(__file__).parents[1] / "contracts/media-agent"
        resources = []
        for path in contracts.glob("*.json"):
            schema = json.loads(path.read_text(encoding="utf-8"))
            if "$id" in schema:
                resources.append((schema["$id"], Resource.from_contents(schema)))
        root = json.loads((contracts / name).read_text(encoding="utf-8"))
        return jsonschema.Draft202012Validator(root, registry=Registry().with_resources(resources))

    def test_default_record_is_explicitly_not_applicable(self):
        record = build_generation_admission()
        validate_generation_admission(record)
        self.assertEqual(record["evidence_available"], "not_applicable")
        self.assertEqual(record["evidence_refs"], [])
        self.schema_validator().validate(record)

    def test_applicable_factors_require_stable_observations(self):
        kwargs = dict(
            evidence_available="true", evidence_used="false",
            generation_valid="true", should_stop_or_escalate="false",
            policy_followed="true", evidence_refs=["source-1#chunk-3"],
            observation_refs=observations(applicable=FACTORS),
        )
        record = build_generation_admission(**kwargs)
        self.schema_validator().validate(record)
        self.assertEqual(validate_generation_admission(record), record)
        for factor in FACTORS:
            broken = copy.deepcopy(record)
            broken["observation_refs"][factor] = []
            with self.assertRaises(ValueError):
                validate_generation_admission(broken)
        for field, value in (
                ("evaluator", {"name": " reviewer", "version": "1"}),
                ("reasons", [" trailing "]),
                ("evidence_refs", ["source#too#many"]),
        ):
            broken = copy.deepcopy(record)
            broken[field] = value
            with self.assertRaises(jsonschema.ValidationError):
                self.schema_validator().validate(broken)
            with self.assertRaises(ValueError):
                validate_generation_admission(broken)

    def test_unavailable_evidence_cannot_be_used_or_referenced(self):
        with self.assertRaises(ValueError):
            build_generation_admission(evidence_available="false", evidence_used="true",
                                       generation_valid="not_applicable",
                                       should_stop_or_escalate="not_applicable",
                                       policy_followed="not_applicable")
        with self.assertRaises(ValueError):
            build_generation_admission(evidence_available="not_applicable",
                                       evidence_refs=["source#chunk"])
        invalid = build_generation_admission()
        invalid["evidence_used"] = "false"
        with self.assertRaises(ValueError):
            validate_generation_admission(invalid)

    def test_typed_and_opaque_evidence_refs_are_both_normalized(self):
        record = build_generation_admission(
            evidence_available="true", evidence_used="true",
            generation_valid="not_applicable", should_stop_or_escalate="not_applicable",
            policy_followed="not_applicable",
            evidence_refs=[{"artifact_ref": REF, "start_seconds": 0, "end_seconds": 1},
                           "source#chunk-1"],
            observation_refs=observations(applicable=("evidence_available", "evidence_used")),
        )
        self.assertEqual(record["evidence_refs"][0]["start_seconds"], 0.0)
        self.schema_validator().validate(record)

    def test_scene_helper_is_advisory_and_does_not_claim_runtime_facts(self):
        provenance = {
            name: {"source": source, "confidence": .9, "sample_count": count,
                   "evidence_refs": ([{"artifact_ref": REF, "start_seconds": 0, "end_seconds": 1}]
                                      if name == "pose" else [])}
            for name, source, count in (
                ("pose", "mediapipe", 1), ("objects", "yolo", 0),
                ("occlusion", "bytetrack", 0), ("face", "insightface", 0),
                ("asr", "whisper", 0))
        }
        requirements = {
            "camera_actor": "required", "ownership": "not_applicable",
            "interaction": "not_applicable", "occlusion": "not_applicable",
            "continuity": "not_applicable", "dialogue": "not_applicable",
            "face": "not_applicable",
        }
        scene = build_scene_control_bundle(
            camera=[{"x": 0, "y": 0}], actor=[{"x": 0, "y": 0}],
            ownership_events=[], interaction_events=[], occlusion_track=[],
            previous_shot={}, current_shot={}, dialogue_events=[], face_events=[],
            observation_provenance=provenance, requirements=requirements)
        record = admission_from_scene_control(scene)
        self.assertTrue(all(record[factor] == "not_applicable" for factor in FACTORS))
        self.assertEqual(record["evidence_refs"], [])
        self.schema_validator().validate(record)

    def test_workflow_keeps_fine_request_when_advisory_record_fails(self):
        record = build_generation_admission(
            generation_valid="false", observation_refs=observations(applicable=("generation_valid",)),
            evaluator={"name": "reviewer", "version": "1"})
        metrics = {name: .9 for name in (
            "story_alignment", "identity_consistency", "motion_quality", "continuity", "artifact_free")}
        result = VideoPromptWorkflow("p1").build_pipeline(
            "artifact://sha256/" + "a" * 64, ["scene:1"], {}, quality=metrics,
            generation_admission=record)
        self.assertIsNotNone(result["fine_request"])
        self.assertEqual(result["generation_admission"]["generation_valid"], "false")
        self.assertEqual(result["stages"][-1]["generation_admission"], record)
        self.schema_validator().validate(result["generation_admission"])
        self.schema_validator("video-generation-pipeline-v1.json").validate(result)
        self.assertNotIn("generation_admission", result["stages"][0]["request"])

    def test_quality_factor_without_trusted_ref_remains_not_applicable(self):
        assessment = {"passed": True}
        self.assertEqual(quality_to_admission_factor(assessment),
                         {"state": "not_applicable", "observation_refs": []})
        self.assertEqual(quality_to_admission_factor(assessment,
                                                     observation_ref="trace://quality/1")["state"],
                         "true")
        with self.assertRaises(ValueError):
            quality_to_admission_factor(assessment, observation_ref="has whitespace")


if __name__ == "__main__":
    unittest.main()

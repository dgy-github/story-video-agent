import json, tempfile, unittest
from pathlib import Path
import jsonschema
from referencing import Registry, Resource
from story_video_agent import generate_action_bundle, export_action_bundle, validate_action_control_bundle

class ActionGeneratorTests(unittest.TestCase):
    def test_bundle_contains_keyframes_trajectory_and_prompt(self):
        bundle = generate_action_bundle("turn_and_leave_v1", sample_fps=4)
        self.assertEqual(bundle["schema"], "action-control-bundle/v1")
        self.assertEqual(len(bundle["trajectory"]), 21)
        self.assertIn("不得左右镜像", bundle["constraint_prompt"])
        schema = json.loads((Path(__file__).parents[1]/"contracts/media-agent/action-control-bundle-v1.json").read_text())
        action_schema = json.loads((Path(__file__).parents[1]/"contracts/media-agent/action-unit-v1.json").read_text())
        registry = Registry().with_resource(action_schema["$id"], Resource.from_contents(action_schema))
        jsonschema.Draft202012Validator(schema, registry=registry).validate(bundle)

    def test_custom_unit_and_deterministic_export(self):
        unit = generate_action_bundle("sit_down_v1")
        with tempfile.TemporaryDirectory() as root:
            target = export_action_bundle(unit, Path(root)/"unit.json")
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), unit)
            self.assertEqual(target.read_text(encoding="utf-8"), export_action_bundle(unit, Path(root)/"unit2.json").read_text(encoding="utf-8"))

    def test_rejects_bad_sample_rate(self):
        with self.assertRaises(ValueError): generate_action_bundle("sit_down_v1", sample_fps=0)

    def test_bundle_validator_rejects_incomplete_or_unexpected_controls(self):
        bundle = generate_action_bundle("sit_down_v1")
        self.assertEqual(validate_action_control_bundle(bundle), bundle)
        bundle["trajectory"].pop()
        with self.assertRaises(ValueError): validate_action_control_bundle(bundle)

if __name__ == "__main__": unittest.main()

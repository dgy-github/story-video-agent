import json, unittest
from pathlib import Path
import jsonschema
from story_video_agent.action_units import *

class ActionUnitTests(unittest.TestCase):
    def test_classic_units_are_five_seconds_and_schema_valid(self):
        schema=json.loads((Path(__file__).parents[1]/"contracts/media-agent/action-unit-v1.json").read_text())
        for action_id in CLASSIC_ACTION_UNITS:
            unit=validate_action_unit(classic_action_unit(action_id))
            jsonschema.Draft202012Validator(schema).validate(unit)
            self.assertEqual(unit["phases"][-1]["end_seconds"], 5)

    def test_unit_rejects_gaps_or_wrong_duration(self):
        unit=classic_action_unit("sit_down_v1"); unit["phases"][1]["start_seconds"]=1.1
        with self.assertRaises(ValueError): validate_action_unit(unit)
        unit=classic_action_unit("sit_down_v1"); unit["duration_seconds"]=6
        with self.assertRaises(ValueError): validate_action_unit(unit)

    def test_fidelity_fail_closed_and_hard_invariants(self):
        good={name:.9 for name in FIDELITY_WEIGHTS}
        self.assertTrue(assess_action_fidelity(good)["passed"])
        failed=assess_action_fidelity(good, ["mirrored_direction"])
        self.assertFalse(failed["passed"]); self.assertEqual(failed["retry_stage"], "action_translation")
        failed=assess_action_fidelity({"timing":.9})
        self.assertEqual(failed["retry_reason"], "fidelity_threshold")

if __name__ == "__main__": unittest.main()

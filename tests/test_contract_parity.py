import json
import unittest
from pathlib import Path

class ContractParityTests(unittest.TestCase):
    def test_task_contracts_are_semantically_identical_to_main_rust_project(self):
        local = Path(__file__).parents[1] / "contracts/media-agent"
        main = Path(r"D:/github_dgy/microcodex-short-drama-studio/contracts/media-agent")
        for name in ("media-gateway-task-v1.json", "media-gateway-task-status-v1.json"):
            self.assertEqual(json.loads((local / name).read_text(encoding="utf-8")),
                             json.loads((main / name).read_text(encoding="utf-8")), name)

if __name__ == "__main__": unittest.main()

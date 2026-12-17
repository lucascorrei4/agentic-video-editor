import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "python"))

import video_editor  # noqa: E402


class VideoEditorInvariantTests(unittest.TestCase):
    def test_self_test_invariants(self):
        video_editor.self_test()

    def test_sample_plan_schema_and_captions(self):
        plan_path = ROOT / "examples" / "sample-plan.json"
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        self.assertEqual(plan["format"]["fps"], 60)
        self.assertGreaterEqual(len(plan["variants"]), 2)

        for variant in plan["variants"]:
            sequence = variant["hook"] + plan["body"]
            captions, duration = video_editor.collect_captions(sequence)
            self.assertGreater(duration, 10.0)
            self.assertGreaterEqual(len(captions), 3)

    def test_cli_help_exits_zero(self):
        res = subprocess.run(
            [sys.executable, str(ROOT / "python" / "video_editor.py"), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0)
        self.assertIn("doctor", res.stdout)
        self.assertIn("render", res.stdout)


if __name__ == "__main__":
    unittest.main()

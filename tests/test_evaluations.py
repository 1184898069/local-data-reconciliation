"""验证行为场景清单与大数据评测器可复现。"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class EvaluationContractTests(unittest.TestCase):
    """用小规模运行检查评测逻辑，再由发布门槛执行百万行版本。"""

    def test_cases_cover_audiences_boundaries_and_negative_routing(self) -> None:
        cases = json.loads((ROOT / "evals" / "cases.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(cases), 8)
        self.assertEqual(
            {"migration", "finance-operations", "qa-data-engineering"},
            {case["segment"] for case in cases if case["expected"]["trigger"]},
        )
        self.assertGreaterEqual(sum(case["kind"] == "boundary" for case in cases), 2)
        self.assertGreaterEqual(sum(case["kind"] == "negative" for case in cases), 3)
        for case in cases:
            self.assertTrue(case["prompt"])
            self.assertEqual(
                {"trigger", "requireConfirmation", "runScript", "boundary", "reportInterpretation"},
                set(case["expected"]),
            )

    def test_large_evaluator_proves_expected_counts_on_small_run(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            result_path = Path(temp) / "result.json"
            result = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "evals" / "run_large_eval.py"),
                    "--rows",
                    "1000",
                    "--output",
                    str(result_path),
                ],
                cwd=ROOT,
                text=True,
                encoding="utf-8",
                capture_output=True,
                check=False,
            )
            self.assertEqual(0, result.returncode, result.stderr)
            evidence = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertEqual(1000, evidence["rowsPerSide"])
            self.assertTrue(evidence["expectedCountsMatch"])
            self.assertTrue(evidence["inputHashesUnchanged"])
            self.assertEqual(998, evidence["actualCounts"]["matched"])
            self.assertEqual(3, evidence["actualOutput"]["totalDifferences"])
            self.assertGreater(evidence["peakRssBytes"], 0)
            self.assertGreater(evidence["peakTempBytes"], 0)
            self.assertNotIn("toolStdout", evidence)
            self.assertNotIn("toolStderr", evidence)


if __name__ == "__main__":
    unittest.main()

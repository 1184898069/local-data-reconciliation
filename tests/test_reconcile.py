"""从公开命令行验证本地对账的核心行为和安全边界。"""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "reconcile.py"


def sha256(path: Path) -> str:
    """返回文件哈希，用于证明测试前后输入字节未变化。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()


class ReconcileCliTests(unittest.TestCase):
    """以临时文件运行公开 CLI，避免测试依赖或污染用户数据。"""

    def make_basic_case(self, root: Path, limits: dict | None = None) -> tuple[Path, Path, Path]:
        """创建同时含匹配、差异、缺失、额外和重复键的最小场景。"""
        left = root / "left.csv"
        right = root / "right.jsonl"
        left.write_text(
            "order_id,amount,status,posted_on\n"
            "1,10.0, PAID ,2026/08/01\n"
            "2,20,pending,2026/08/02\n"
            "2,20,pending,2026/08/02\n"
            "3,30,refund,2026/08/03\n"
            "4,40,paid,2026/08/04\n",
            encoding="utf-8",
            newline="",
        )
        right.write_text(
            "\n".join(
                json.dumps(row, separators=(",", ":"))
                for row in (
                    {"id": "1", "total": "10.00", "state": "paid", "date": "2026-08-01"},
                    {"id": "2", "total": "20", "state": "pending", "date": "2026-08-02"},
                    {"id": "3", "total": "31", "state": "refund", "date": "2026-08-03"},
                    {"id": "5", "total": "50", "state": "paid", "date": "2026-08-05"},
                )
            )
            + "\n",
            encoding="utf-8",
            newline="",
        )
        spec = root / "spec.json"
        spec.write_text(
            json.dumps(
                {
                    "left": {"path": "left.csv", "format": "csv"},
                    "right": {"path": "right.jsonl", "format": "jsonl", "encoding": "utf-8"},
                    "keys": [
                        {"left": "order_id", "right": "id", "normalize": {"trim": True}}
                    ],
                    "fields": [
                        {"left": "amount", "right": "total", "type": "decimal", "scale": 2},
                        {
                            "left": "status",
                            "right": "state",
                            "type": "text",
                            "trim": True,
                            "casefold": True,
                        },
                        {
                            "left": "posted_on",
                            "right": "date",
                            "type": "date",
                            "leftFormat": "%Y/%m/%d",
                            "rightFormat": "%Y-%m-%d",
                        },
                    ],
                    **({"limits": limits} if limits else {}),
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return spec, left, right

    def run_cli(self, spec: Path, output: Path) -> subprocess.CompletedProcess[str]:
        """运行用户实际使用的命令，并完整捕获可审计的退出状态。"""
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--spec", str(spec), "--output", str(output)],
            cwd=ROOT,
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=False,
        )

    def test_basic_case_is_deterministic_and_keeps_inputs_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            spec, left, right = self.make_basic_case(root)
            before = (sha256(left), sha256(right))

            first_output = root / "out-1"
            second_output = root / "out-2"
            first = self.run_cli(spec, first_output)
            second = self.run_cli(spec, second_output)

            self.assertEqual(0, first.returncode, first.stderr)
            self.assertEqual(0, second.returncode, second.stderr)
            report = json.loads((first_output / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(
                {
                    "leftRows": 5,
                    "rightRows": 4,
                    "matched": 1,
                    "mismatch": 1,
                    "missingRight": 1,
                    "extraRight": 1,
                    "duplicateLeftKeys": 1,
                    "duplicateRightKeys": 0,
                },
                report["counts"],
            )
            details = [json.loads(line) for line in (first_output / "differences.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(
                ["duplicate-left", "missing-right", "extra-right", "mismatch"],
                [item["type"] for item in details],
            )
            self.assertEqual(["amount"], [field["field"] for field in details[-1]["changedFields"]])
            self.assertEqual(before, (sha256(left), sha256(right)))
            self.assertTrue(report["inputsUnchanged"])
            self.assertEqual(
                (first_output / "differences.jsonl").read_bytes(),
                (second_output / "differences.jsonl").read_bytes(),
            )
            self.assertFalse((first_output / ".work.sqlite3").exists())

    def test_unknown_spec_field_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            spec, _, _ = self.make_basic_case(root)
            value = json.loads(spec.read_text(encoding="utf-8"))
            value["unknown"] = True
            spec.write_text(json.dumps(value), encoding="utf-8")

            result = self.run_cli(spec, root / "out")

            self.assertEqual(2, result.returncode)
            self.assertIn("SPEC_UNKNOWN_FIELD", result.stderr)
            failure = json.loads((root / "out" / "failure.json").read_text(encoding="utf-8"))
            self.assertEqual("SPEC_UNKNOWN_FIELD", failure["code"])
            self.assertFalse((root / "out" / "report.json").exists())

    def test_output_limit_truncates_details_but_not_counts(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            spec, _, _ = self.make_basic_case(root, {"maxOutputRows": 2})
            output = root / "out"

            result = self.run_cli(spec, output)

            self.assertEqual(0, result.returncode, result.stderr)
            report = json.loads((output / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(4, report["output"]["totalDifferences"])
            self.assertEqual(2, report["output"]["writtenRows"])
            self.assertTrue(report["output"]["truncated"])
            self.assertEqual(2, len((output / "differences.jsonl").read_text(encoding="utf-8").splitlines()))

    def test_row_limit_writes_only_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            spec, _, _ = self.make_basic_case(root, {"maxRowsPerSide": 2})
            output = root / "out"

            result = self.run_cli(spec, output)

            self.assertEqual(3, result.returncode)
            failure = json.loads((output / "failure.json").read_text(encoding="utf-8"))
            self.assertEqual("ROW_LIMIT_EXCEEDED", failure["code"])
            self.assertEqual("maxRowsPerSide", failure["triggeredLimit"])
            self.assertEqual(3, failure["processedCounts"]["leftRows"])
            self.assertEqual(["failure.json"], sorted(path.name for path in output.iterdir()))

    def test_malformed_jsonl_reports_input_error_without_record_values(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            spec, _, right = self.make_basic_case(root)
            right.write_text(
                '{"id":"1","total":"10","state":"paid","date":"2026-08-01","private":"secret-value"}\n'
                "not-json\n",
                encoding="utf-8",
            )

            result = self.run_cli(spec, root / "out")

            self.assertEqual(2, result.returncode)
            self.assertIn("JSONL_INVALID", result.stderr)
            self.assertNotIn("secret-value", result.stderr)

    def test_existing_output_directory_is_never_modified(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            spec, _, _ = self.make_basic_case(root)
            output = root / "out"
            output.mkdir()
            marker = output / "keep.txt"
            marker.write_text("keep", encoding="utf-8")

            result = self.run_cli(spec, output)

            self.assertEqual(2, result.returncode)
            self.assertIn("OUTPUT_EXISTS", result.stderr)
            self.assertEqual("keep", marker.read_text(encoding="utf-8"))
            self.assertEqual(["keep.txt"], sorted(path.name for path in output.iterdir()))

    def test_tsv_input_and_null_values_are_supported(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            left = root / "left.tsv"
            right = root / "right.csv"
            left.write_text("id\tnote\n1\tN/A\n", encoding="utf-8")
            right.write_text("id,note\n1,\n", encoding="utf-8")
            spec = root / "spec.json"
            spec.write_text(
                json.dumps(
                    {
                        "left": {"path": "left.tsv", "format": "tsv"},
                        "right": {"path": "right.csv", "format": "csv"},
                        "keys": [{"left": "id", "right": "id"}],
                        "fields": [
                            {
                                "left": "note",
                                "right": "note",
                                "type": "text",
                                "nullValues": ["N/A", ""],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            result = self.run_cli(spec, root / "out")

            self.assertEqual(0, result.returncode, result.stderr)
            report = json.loads((root / "out" / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(1, report["counts"]["matched"])


class NormalizationTests(unittest.TestCase):
    """直接覆盖金额和日期规范化，精确锁定业务语义。"""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location("reconcile", SCRIPT)
        if spec is None or spec.loader is None:
            raise RuntimeError("无法加载对账脚本")
        cls.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.module)

    def test_decimal_uses_numeric_equivalence_and_half_even_scale(self) -> None:
        self.assertEqual("10", self.module.normalize_value("10.00", {"type": "decimal"}, "left"))
        self.assertEqual("2.34", self.module.normalize_value("2.345", {"type": "decimal", "scale": 2}, "left"))

    def test_date_uses_the_format_for_each_side(self) -> None:
        rule = {"type": "date", "leftFormat": "%Y/%m/%d", "rightFormat": "%d-%m-%Y"}
        self.assertEqual("2026-08-31", self.module.normalize_value("2026/08/31", rule, "left"))
        self.assertEqual("2026-08-31", self.module.normalize_value("31-08-2026", rule, "right"))


if __name__ == "__main__":
    unittest.main()

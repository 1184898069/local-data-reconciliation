"""从公开命令行验证本地对账的核心行为和安全边界。"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock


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

    def test_temp_limit_is_enforced_by_sqlite_page_cap(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            spec, _, _ = self.make_basic_case(root, {"maxTempBytes": 4096})
            output = root / "out"

            result = self.run_cli(spec, output)

            self.assertEqual(3, result.returncode)
            failure = json.loads((output / "failure.json").read_text(encoding="utf-8"))
            self.assertEqual("TEMP_LIMIT_EXCEEDED", failure["code"])
            self.assertEqual("maxTempBytes", failure["triggeredLimit"])

    def test_malformed_jsonl_reports_input_error_without_record_values(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            spec, _, right = self.make_basic_case(root)
            right.write_text(
                '{"id":"1","total":"10","state":"paid","date":"2026-08-01","private":"secret-value"}\n'
                '{"id":"2","total":"20","state":"pending","date":"2026-08-02","private":NaN}\n',
                encoding="utf-8",
            )

            result = self.run_cli(spec, root / "out")

            self.assertEqual(2, result.returncode)
            self.assertIn("JSONL_INVALID", result.stderr)
            self.assertNotIn("secret-value", result.stderr)

    def test_jsonl_decimal_literals_keep_full_precision(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            left = root / "left.jsonl"
            right = root / "right.jsonl"
            left.write_text('{"id":"1","amount":12345678901234567890.1}\n', encoding="utf-8")
            right.write_text('{"id":"1","amount":12345678901234567890.2}\n', encoding="utf-8")
            spec = root / "spec.json"
            spec.write_text(
                json.dumps(
                    {
                        "left": {"path": "left.jsonl", "format": "jsonl"},
                        "right": {"path": "right.jsonl", "format": "jsonl"},
                        "keys": [{"left": "id", "right": "id"}],
                        "fields": [{"left": "amount", "right": "amount", "type": "decimal"}],
                    }
                ),
                encoding="utf-8",
            )

            result = self.run_cli(spec, root / "out")

            self.assertEqual(0, result.returncode, result.stderr)
            report = json.loads((root / "out" / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(0, report["counts"]["matched"])
            self.assertEqual(1, report["counts"]["mismatch"])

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
        self.assertEqual("0.00", self.module.normalize_value("-0", {"type": "decimal", "scale": 2}, "left"))

    def test_large_decimals_remain_exactly_distinct(self) -> None:
        first = "123456789012345678901234567890"
        second = "123456789012345678901234567891"
        self.assertEqual(first, self.module.normalize_value(first, {"type": "decimal"}, "left"))
        self.assertEqual(second, self.module.normalize_value(second, {"type": "decimal"}, "left"))

    def test_extreme_values_fail_before_expanding_memory(self) -> None:
        with self.assertRaises(self.module.ReconcileFailure) as decimal_error:
            self.module.normalize_value("1e999999", {"type": "decimal"}, "left")
        self.assertEqual("VALUE_TOO_LARGE", decimal_error.exception.code)
        with self.assertRaises(self.module.ReconcileFailure) as text_error:
            self.module.normalize_value(
                "x" * (self.module.MAX_NORMALIZED_VALUE_CHARS + 1),
                {"type": "text"},
                "left",
            )
        self.assertEqual("VALUE_TOO_LARGE", text_error.exception.code)

    def test_date_uses_the_format_for_each_side(self) -> None:
        rule = {"type": "date", "leftFormat": "%Y/%m/%d", "rightFormat": "%d-%m-%Y"}
        self.assertEqual("2026-08-31", self.module.normalize_value("2026/08/31", rule, "left"))
        self.assertEqual("2026-08-31", self.module.normalize_value("31-08-2026", rule, "right"))

    def test_final_hash_change_fails_even_when_metadata_is_stable(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            spec, _, _ = ReconcileCliTests().make_basic_case(root)
            output = root / "out"
            hashes = ["left-before", "right-before", "left-after", "right-before"]
            with mock.patch.object(self.module, "hash_file", side_effect=hashes):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    result = self.module.main(["--spec", str(spec), "--output", str(output)])
            self.assertEqual(5, result)
            failure = json.loads((output / "failure.json").read_text(encoding="utf-8"))
            self.assertEqual("INPUT_CHANGED", failure["code"])
            self.assertEqual(["failure.json"], sorted(path.name for path in output.iterdir()))

    def test_output_creation_race_never_cleans_foreign_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            spec, _, _ = ReconcileCliTests().make_basic_case(root)
            output = root / "out"
            original_mkdir = Path.mkdir

            def raced_mkdir(path, mode=0o777, parents=False, exist_ok=False):
                original_mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)
                (path / "foreign.txt").write_text("keep", encoding="utf-8")
                raise FileExistsError

            with mock.patch.object(Path, "mkdir", new=raced_mkdir):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    result = self.module.main(["--spec", str(spec), "--output", str(output)])

            self.assertEqual(2, result)
            self.assertEqual("keep", (output / "foreign.txt").read_text(encoding="utf-8"))
            self.assertEqual(["foreign.txt"], sorted(path.name for path in output.iterdir()))

    def test_sqlite_disk_and_heap_limits_are_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            database = root / ".work.sqlite3"
            disk_limit = 64 * 1024 * 1024
            connection = self.module.create_database(database, disk_limit)
            try:
                configured = connection.execute("PRAGMA temp_store").fetchone()
                self.assertIsNotNone(configured)
                self.assertEqual(2, configured[0])
                heap_limit = connection.execute("PRAGMA hard_heap_limit").fetchone()[0]
                self.assertGreater(heap_limit, 0)
                self.assertLessEqual(heap_limit, self.module.MAX_SQLITE_HEAP_BYTES)
                page_size = connection.execute("PRAGMA page_size").fetchone()[0]
                max_pages = connection.execute("PRAGMA max_page_count").fetchone()[0]
                self.assertLessEqual(page_size * max_pages, disk_limit)
                scratch = root / "etilqs_test"
                scratch.write_bytes(b"1234567")
                self.assertGreaterEqual(self.module.temp_bytes(database), database.stat().st_size + 7)
            finally:
                connection.close()

    def test_sqlite_forced_file_temp_fails_closed(self) -> None:
        class ForcedFileTemp:
            """模拟编译时强制临时数据写入外部文件的 SQLite 运行时。"""

            def execute(self, sql):
                if sql == "PRAGMA temp_store":
                    return mock.Mock(fetchone=lambda: (2,))
                if sql == "PRAGMA compile_options":
                    return mock.Mock(fetchall=lambda: [("TEMP_STORE=0",)])
                return mock.Mock()

            def executescript(self, _sql):
                return None

            def close(self):
                return None

        with tempfile.TemporaryDirectory() as temp:
            database = Path(temp) / ".work.sqlite3"
            with mock.patch.object(self.module.sqlite3, "connect", return_value=ForcedFileTemp()):
                with self.assertRaises(self.module.ReconcileFailure) as error:
                    self.module.create_database(database)
        self.assertEqual("SQLITE_MEMORY_GUARD_UNAVAILABLE", error.exception.code)
        self.assertNotIn("temp_store_directory", SCRIPT.read_text(encoding="utf-8"))

    def test_sqlite_memory_guard_probe_must_reject_real_overallocation(self) -> None:
        fake_subprocess = mock.Mock(run=mock.Mock(return_value=mock.Mock(returncode=1)))
        with mock.patch.object(self.module, "_sqlite_memory_guard_verified", False, create=True):
            with mock.patch.object(self.module, "subprocess", fake_subprocess, create=True):
                with self.assertRaises(self.module.ReconcileFailure) as error:
                    self.module.verify_sqlite_memory_guard()
        self.assertEqual("SQLITE_MEMORY_GUARD_UNAVAILABLE", error.exception.code)

    def test_delimited_record_and_column_bounds_apply_before_projection(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            oversized = root / "oversized.csv"
            oversized.write_text('id,note\n1,"' + "x" * 40 + '"\n', encoding="utf-8")
            file_spec = {"path": oversized, "format": "csv", "encoding": "utf-8"}
            with mock.patch.object(self.module, "MAX_DELIMITED_RECORD_CHARS", 32, create=True):
                with self.assertRaises(self.module.ReconcileFailure) as record_error:
                    list(self.module.iter_rows(file_spec, ["id", "note"], "left"))
            self.assertEqual("DELIMITED_RECORD_TOO_LARGE", record_error.exception.code)

            wide = root / "wide.csv"
            wide.write_text("a,b,c\n1,2,3\n", encoding="utf-8")
            file_spec["path"] = wide
            with mock.patch.object(self.module, "MAX_DELIMITED_COLUMNS", 2, create=True):
                with self.assertRaises(self.module.ReconcileFailure) as column_error:
                    list(self.module.iter_rows(file_spec, ["a"], "left"))
            self.assertEqual("DELIMITED_COLUMN_LIMIT_EXCEEDED", column_error.exception.code)

    def test_delimited_unclosed_quote_fails_closed(self) -> None:
        """截断的带引号字段必须报错，不能生成看似完整的对账结果。"""
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "truncated.csv"
            path.write_text('id,note\n1,"unterminated\ncontinued', encoding="utf-8")
            file_spec = {"path": path, "format": "csv", "encoding": "utf-8"}

            with self.assertRaises(self.module.ReconcileFailure) as error:
                list(self.module.iter_rows(file_spec, ["id", "note"], "left"))

        self.assertEqual("DELIMITED_INVALID", error.exception.code)

    def test_normalized_record_limit_stops_before_accumulating_later_fields(self) -> None:
        row = {"id": "1", "a": "a", "b": "b", "c": "c"}
        spec = {
            "keys": [{"left": "id", "normalize": {}}],
            "fields": [
                {"left": "a"},
                {"left": "b"},
                {"left": "c"},
            ],
        }
        normalized = iter(("k", "x" * 60, "y" * 60))

        def bounded_normalize(*_args):
            return next(normalized)

        with mock.patch.object(self.module, "MAX_NORMALIZED_RECORD_BYTES", 100):
            with mock.patch.object(self.module, "normalize_value", side_effect=bounded_normalize) as normalize:
                with self.assertRaises(self.module.ReconcileFailure) as error:
                    self.module.normalize_record(row, 2, spec, "left")
        self.assertEqual("RECORD_TOO_LARGE", error.exception.code)
        self.assertEqual(3, normalize.call_count)

    def test_runtime_limit_interrupts_work_inside_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            spec, _, _ = ReconcileCliTests().make_basic_case(root, {"maxRuntimeSeconds": 1})
            output = root / "out"

            def slow_sql(connection, check):
                connection.execute(
                    "WITH RECURSIVE counter(value) AS ("
                    "VALUES(0) UNION ALL SELECT value + 1 FROM counter WHERE value < 20000000"
                    ") SELECT SUM(value) FROM counter"
                ).fetchone()
                return {}

            started = time.monotonic()
            with mock.patch.object(self.module, "build_counts", side_effect=slow_sql):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    result = self.module.main(["--spec", str(spec), "--output", str(output)])
            self.assertEqual(3, result)
            self.assertLess(time.monotonic() - started, 5)
            failure = json.loads((output / "failure.json").read_text(encoding="utf-8"))
            self.assertEqual("RUNTIME_LIMIT_EXCEEDED", failure["code"])


if __name__ == "__main__":
    unittest.main()

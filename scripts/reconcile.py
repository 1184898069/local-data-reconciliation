#!/usr/bin/env python3
"""以有界资源对账本地 CSV、TSV 或 JSONL 文件，并生成可审计结果。"""

from __future__ import annotations

import argparse
import codecs
import csv
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from typing import Callable, Iterator, TextIO


VERSION = "1.0.0"
BATCH_SIZE = 1_000
MAX_SPEC_BYTES = 1024 * 1024
MAX_FIELD_CHARS = 8 * 1024 * 1024
# 这些固定内部边界限制单值、单行和单批内存；用户规格不能放宽。
MAX_DELIMITED_RECORD_CHARS = 8 * 1024 * 1024
MAX_DELIMITED_COLUMNS = 10_000
MAX_DELIMITERS_PER_RECORD = 100_000
MAX_NORMALIZED_VALUE_CHARS = 64 * 1024
MAX_NORMALIZED_RECORD_BYTES = 1024 * 1024
MAX_BATCH_BYTES = 8 * 1024 * 1024
MAX_SQLITE_HEAP_BYTES = 256 * 1024 * 1024
SQLITE_MEMORY_PROBE_LIMIT_BYTES = 8 * 1024 * 1024
SQLITE_MEMORY_PROBE_ROWS = 24
_sqlite_memory_guard_verified = False
DEFAULT_LIMITS = {
    "maxInputBytesPerSide": 2 * 1024**3,
    "maxRowsPerSide": 10_000_000,
    "maxTempBytes": 10 * 1024**3,
    "maxOutputRows": 100_000,
    "maxRuntimeSeconds": 3_600,
}


class ReconcileFailure(Exception):
    """携带稳定错误代码、处理阶段、退出码和触发上限。"""

    def __init__(
        self,
        code: str,
        stage: str,
        message: str,
        exit_code: int = 2,
        triggered_limit: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.stage = stage
        self.exit_code = exit_code
        self.triggered_limit = triggered_limit
        self.processed_counts = {"leftRows": 0, "rightRows": 0}


class BoundedDelimitedLines:
    """在 csv 解析器物化字段前限制单条逻辑记录和分隔符数量。"""

    def __init__(self, source: TextIO, delimiter: str, side: str) -> None:
        """接收已打开文本流、单字符分隔符和用于脱敏错误阶段的输入侧。"""
        self.source = source
        self.delimiter = delimiter
        self.side = side
        self.record_chars = 0
        self.delimiter_chars = 0

    def __iter__(self) -> BoundedDelimitedLines:
        return self

    def __next__(self) -> str:
        """返回下一物理行；当前逻辑记录越界时在交给 csv 解析器前失败。"""
        remaining = MAX_DELIMITED_RECORD_CHARS - self.record_chars
        raw = self.source.readline(remaining + 1)
        if raw == "":
            raise StopIteration
        self.record_chars += len(raw)
        self.delimiter_chars += raw.count(self.delimiter)
        if self.record_chars > MAX_DELIMITED_RECORD_CHARS:
            raise ReconcileFailure(
                "DELIMITED_RECORD_TOO_LARGE",
                f"import-{self.side}",
                "a delimited logical record exceeds the safety limit",
            )
        if self.delimiter_chars > MAX_DELIMITERS_PER_RECORD:
            raise ReconcileFailure(
                "DELIMITED_COLUMN_LIMIT_EXCEEDED",
                f"import-{self.side}",
                "a delimited logical record has too many delimiter characters",
            )
        return raw

    def finish_record(self) -> None:
        """由 csv 解析器产出完整记录后重置下一条记录的前置计数。"""
        self.record_chars = 0
        self.delimiter_chars = 0


def canonical_json(value: object) -> str:
    """用固定 JSON 形式保存键和值，保证比较与输出顺序可重复。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def utc_now() -> str:
    """返回便于审计的 UTC 时间。"""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def reject_json_constant(_value: str) -> None:
    """拒绝 JSON 标准之外的 NaN 和 Infinity 数字常量。"""
    raise ValueError("non-standard JSON number")


def require_object(value: object, stage: str, label: str) -> dict:
    """校验 JSON 对象边界，避免后续出现含糊的类型错误。"""
    if not isinstance(value, dict):
        raise ReconcileFailure("SPEC_TYPE_INVALID", stage, f"{label} must be an object")
    return value


def reject_unknown(value: dict, allowed: set[str], stage: str, label: str) -> None:
    """拒绝拼写错误或未支持字段，防止规则被静默忽略。"""
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ReconcileFailure(
            "SPEC_UNKNOWN_FIELD", stage, f"{label} contains unsupported field: {unknown[0]}"
        )


def require_name(value: object, stage: str, label: str) -> str:
    """读取非空列名或路径文本。"""
    if not isinstance(value, str) or not value:
        raise ReconcileFailure("SPEC_VALUE_INVALID", stage, f"{label} must be a non-empty string")
    return value


def validate_null_values(value: object, stage: str, label: str) -> list:
    """限制 nullValues 为标量数组，便于跨 CSV 与 JSONL 一致比较。"""
    if value is None:
        return []
    if not isinstance(value, list) or any(isinstance(item, (dict, list)) for item in value):
        raise ReconcileFailure("SPEC_VALUE_INVALID", stage, f"{label} must be an array of scalars")
    return value


def validate_text_options(value: dict, stage: str, label: str) -> dict:
    """校验文本规则并填充稳定默认值。"""
    reject_unknown(value, {"trim", "casefold", "nullValues"}, stage, label)
    result = dict(value)
    for option in ("trim", "casefold"):
        if option in result and not isinstance(result[option], bool):
            raise ReconcileFailure("SPEC_VALUE_INVALID", stage, f"{label}.{option} must be boolean")
        result.setdefault(option, False)
    result["nullValues"] = validate_null_values(result.get("nullValues"), stage, f"{label}.nullValues")
    return result


def validate_file_spec(value: object, base: Path, side: str) -> dict:
    """解析单侧文件配置；输入路径统一为绝对普通文件路径。"""
    stage = "spec"
    item = require_object(value, stage, side)
    reject_unknown(item, {"path", "format", "encoding"}, stage, side)
    path_text = require_name(item.get("path"), stage, f"{side}.path")
    format_name = item.get("format")
    if format_name not in {"csv", "tsv", "jsonl"}:
        raise ReconcileFailure("SPEC_FORMAT_UNSUPPORTED", stage, f"{side}.format must be csv, tsv, or jsonl")
    encoding = item.get("encoding", "utf-8-sig")
    require_name(encoding, stage, f"{side}.encoding")
    try:
        codecs.lookup(encoding)
    except LookupError as exc:
        raise ReconcileFailure("SPEC_ENCODING_INVALID", stage, f"{side}.encoding is unknown") from exc
    path = Path(path_text)
    if not path.is_absolute():
        path = base / path
    path = path.resolve()
    if not path.is_file():
        raise ReconcileFailure("INPUT_NOT_FILE", "preflight", f"{side} input is not a regular file")
    return {"path": path, "format": format_name, "encoding": encoding}


def validate_limits(value: object) -> dict[str, int]:
    """合并资源保护上限；所有公开上限都必须是正整数。"""
    stage = "spec"
    if value is None:
        return dict(DEFAULT_LIMITS)
    item = require_object(value, stage, "limits")
    reject_unknown(item, set(DEFAULT_LIMITS), stage, "limits")
    result = dict(DEFAULT_LIMITS)
    for name, limit in item.items():
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ReconcileFailure("SPEC_LIMIT_INVALID", stage, f"limits.{name} must be a positive integer")
        result[name] = limit
    return result


def validate_keys(value: object) -> list[dict]:
    """校验显式单键或复合键映射，不推测同名列。"""
    if not isinstance(value, list) or not value:
        raise ReconcileFailure("SPEC_KEYS_REQUIRED", "spec", "keys must be a non-empty array")
    result: list[dict] = []
    left_names: set[str] = set()
    right_names: set[str] = set()
    for index, raw in enumerate(value):
        label = f"keys[{index}]"
        item = require_object(raw, "spec", label)
        reject_unknown(item, {"left", "right", "normalize"}, "spec", label)
        left = require_name(item.get("left"), "spec", f"{label}.left")
        right = require_name(item.get("right"), "spec", f"{label}.right")
        if left in left_names or right in right_names:
            raise ReconcileFailure("SPEC_MAPPING_DUPLICATE", "spec", f"{label} repeats a mapped key column")
        normalize_raw = item.get("normalize", {})
        normalize = validate_text_options(
            require_object(normalize_raw, "spec", f"{label}.normalize"),
            "spec",
            f"{label}.normalize",
        )
        result.append({"left": left, "right": right, "normalize": normalize})
        left_names.add(left)
        right_names.add(right)
    return result


def validate_fields(value: object) -> list[dict]:
    """校验待比较列及其文本、金额或日期规范化规则。"""
    if not isinstance(value, list) or not value:
        raise ReconcileFailure("SPEC_FIELDS_REQUIRED", "spec", "fields must be a non-empty array")
    result: list[dict] = []
    left_names: set[str] = set()
    right_names: set[str] = set()
    for index, raw in enumerate(value):
        label = f"fields[{index}]"
        item = require_object(raw, "spec", label)
        field_type = item.get("type")
        common = {"left", "right", "type", "nullValues"}
        allowed = {
            "text": common | {"trim", "casefold"},
            "decimal": common | {"scale"},
            "date": common | {"leftFormat", "rightFormat"},
        }
        if field_type not in allowed:
            raise ReconcileFailure("SPEC_TYPE_UNSUPPORTED", "spec", f"{label}.type is unsupported")
        reject_unknown(item, allowed[field_type], "spec", label)
        left = require_name(item.get("left"), "spec", f"{label}.left")
        right = require_name(item.get("right"), "spec", f"{label}.right")
        if left in left_names or right in right_names:
            raise ReconcileFailure("SPEC_MAPPING_DUPLICATE", "spec", f"{label} repeats a mapped field column")
        rule = dict(item)
        rule["nullValues"] = validate_null_values(item.get("nullValues"), "spec", f"{label}.nullValues")
        if field_type == "text":
            for option in ("trim", "casefold"):
                if option in item and not isinstance(item[option], bool):
                    raise ReconcileFailure("SPEC_VALUE_INVALID", "spec", f"{label}.{option} must be boolean")
                rule.setdefault(option, False)
        elif field_type == "decimal" and "scale" in item:
            scale = item["scale"]
            if isinstance(scale, bool) or not isinstance(scale, int) or not 0 <= scale <= 18:
                raise ReconcileFailure("SPEC_VALUE_INVALID", "spec", f"{label}.scale must be an integer from 0 to 18")
        elif field_type == "date":
            require_name(item.get("leftFormat"), "spec", f"{label}.leftFormat")
            require_name(item.get("rightFormat"), "spec", f"{label}.rightFormat")
        result.append(rule)
        left_names.add(left)
        right_names.add(right)
    return result


def load_spec(path: Path) -> dict:
    """读取并完全校验 JSON 规格；返回可直接执行的规范化字典。"""
    stage = "spec"
    path = path.resolve()
    if not path.is_file():
        raise ReconcileFailure("SPEC_NOT_FILE", stage, "spec path is not a regular file")
    if path.stat().st_size > MAX_SPEC_BYTES:
        raise ReconcileFailure("SPEC_TOO_LARGE", stage, "spec exceeds the 1 MiB safety limit")
    try:
        raw_bytes = path.read_bytes()
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReconcileFailure("SPEC_JSON_INVALID", stage, "spec is not valid UTF-8 JSON") from exc
    item = require_object(raw, stage, "spec")
    reject_unknown(item, {"left", "right", "keys", "fields", "limits"}, stage, "spec")
    for required in ("left", "right", "keys", "fields"):
        if required not in item:
            raise ReconcileFailure("SPEC_REQUIRED_FIELD", stage, f"spec is missing {required}")
    limits = validate_limits(item.get("limits"))
    left = validate_file_spec(item["left"], path.parent, "left")
    right = validate_file_spec(item["right"], path.parent, "right")
    try:
        same_input = os.path.samefile(left["path"], right["path"])
    except OSError:
        same_input = left["path"] == right["path"]
    if same_input:
        raise ReconcileFailure("INPUTS_MUST_DIFFER", "preflight", "left and right inputs must be different files")
    for side, file_spec in (("left", left), ("right", right)):
        if file_spec["path"].stat().st_size > limits["maxInputBytesPerSide"]:
            raise ReconcileFailure(
                "INPUT_SIZE_LIMIT_EXCEEDED",
                "preflight",
                f"{side} input exceeds maxInputBytesPerSide",
                3,
                "maxInputBytesPerSide",
            )
    return {
        "left": left,
        "right": right,
        "keys": validate_keys(item["keys"]),
        "fields": validate_fields(item["fields"]),
        "limits": limits,
        "specSha256": hashlib.sha256(raw_bytes).hexdigest(),
    }


def text_value(value: object, rule: dict) -> str | None:
    """按同一文本规则处理值和 null 标记。"""
    if value is None:
        return None

    def transform(raw: object) -> str:
        result = str(raw)
        if rule.get("trim"):
            result = result.strip()
        if rule.get("casefold"):
            result = result.casefold()
        return result

    normalized = transform(value)
    if normalized in {transform(item) for item in rule.get("nullValues", []) if item is not None}:
        return None
    return normalized


def normalize_value(value: object, rule: dict, side: str) -> str | None:
    """将单个值规范为可比较文本；解析失败只报告列和行，不回显原值。"""
    def bounded(normalized: str | None) -> str | None:
        """限制规范化结果，避免指数金额或超长文本造成无界内存分配。"""
        if normalized is not None and len(normalized) > MAX_NORMALIZED_VALUE_CHARS:
            raise ReconcileFailure(
                "VALUE_TOO_LARGE",
                f"import-{side}",
                f"a normalized value exceeds the {MAX_NORMALIZED_VALUE_CHARS}-character safety limit",
            )
        return normalized

    field_type = rule.get("type", "text")
    if field_type == "text":
        return bounded(text_value(value, rule))
    null_probe = bounded(text_value(value, {"trim": True, "nullValues": rule.get("nullValues", [])}))
    if null_probe is None:
        return None
    if field_type == "decimal":
        try:
            number = Decimal(null_probe)
            if not number.is_finite():
                raise InvalidOperation
            if "scale" in rule:
                scale = rule["scale"]
                integer_digits = max(number.adjusted() + 1, 1)
                rendered_length = int(number.is_signed()) + integer_digits + (scale + 1 if scale else 0)
                if rendered_length > MAX_NORMALIZED_VALUE_CHARS:
                    raise ReconcileFailure(
                        "VALUE_TOO_LARGE",
                        f"import-{side}",
                        f"a normalized value exceeds the {MAX_NORMALIZED_VALUE_CHARS}-character safety limit",
                    )
                quantum = Decimal(1).scaleb(-scale)
                with localcontext() as context:
                    context.prec = max(28, integer_digits + scale + 2)
                    number = number.quantize(quantum, rounding=ROUND_HALF_EVEN)
                if number == 0:
                    number = abs(number)
                return f"{number:.{scale}f}"
            if number == 0:
                return "0"
            digits = len(number.as_tuple().digits)
            exponent = number.as_tuple().exponent
            if exponent >= 0:
                rendered_length = digits + exponent
            elif digits + exponent > 0:
                rendered_length = digits + 1
            else:
                rendered_length = 2 - exponent
            rendered_length += int(number.is_signed())
            if rendered_length > MAX_NORMALIZED_VALUE_CHARS:
                raise ReconcileFailure(
                    "VALUE_TOO_LARGE",
                    f"import-{side}",
                    f"a normalized value exceeds the {MAX_NORMALIZED_VALUE_CHARS}-character safety limit",
                )
            normalized = format(number, "f")
            if "." in normalized:
                normalized = normalized.rstrip("0").rstrip(".")
            return normalized
        except (InvalidOperation, ValueError) as exc:
            raise ReconcileFailure("VALUE_DECIMAL_INVALID", f"import-{side}", "a configured decimal value is invalid") from exc
    if field_type == "date":
        format_name = rule[f"{side}Format"]
        try:
            return datetime.strptime(null_probe, format_name).date().isoformat()
        except ValueError as exc:
            raise ReconcileFailure("VALUE_DATE_INVALID", f"import-{side}", "a configured date value is invalid") from exc
    raise ReconcileFailure("SPEC_TYPE_UNSUPPORTED", "spec", "field type is unsupported")


def file_snapshot(path: Path) -> dict[str, int]:
    """记录低成本文件身份，供结束时检查运行期间变更。"""
    stat = path.stat()
    return {
        "size": stat.st_size,
        "mtimeNs": stat.st_mtime_ns,
        "device": stat.st_dev,
        "inode": stat.st_ino,
    }


def temp_bytes(database: Path) -> int:
    """统计输出目录内可见工作文件；SQLite 临时排序被强制保存在有硬上限的内存中。"""
    outputs = {"report.json", "differences.jsonl", "differences.jsonl.tmp", "failure.json"}
    visible = sum(
        path.stat().st_size
        for path in database.parent.iterdir()
        if path.is_file() and path.name not in outputs
    )
    return visible


def hash_file(path: Path, check: Callable[[], None]) -> str:
    """分块计算输入哈希，并在大文件读取期间持续检查运行时间。"""
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
            check()
    return digest.hexdigest()


def required_columns(spec: dict, side: str) -> list[str]:
    """返回实际投影的键列和比较列，避免保存无关字段。"""
    return list(dict.fromkeys([item[side] for item in spec["keys"] + spec["fields"]]))


def iter_rows(file_spec: dict, columns: list[str], side: str) -> Iterator[tuple[int, dict]]:
    """严格逐条解析 CSV、TSV 或 JSONL，并验证所有配置列存在。"""
    path = file_spec["path"]
    encoding = file_spec["encoding"]
    format_name = file_spec["format"]
    if format_name in {"csv", "tsv"}:
        csv.field_size_limit(MAX_FIELD_CHARS)
        try:
            with path.open("r", encoding=encoding, newline="") as source:
                delimiter = "," if format_name == "csv" else "\t"
                bounded_lines = BoundedDelimitedLines(source, delimiter, side)
                reader = csv.reader(bounded_lines, delimiter=delimiter, strict=True)
                try:
                    headers = next(reader)
                except StopIteration:
                    headers = []
                bounded_lines.finish_record()
                if (
                    not headers
                    or any(not name for name in headers)
                    or len(headers) != len(set(headers))
                ):
                    raise ReconcileFailure("DELIMITED_HEADER_INVALID", f"import-{side}", "header is empty or contains duplicate columns")
                if len(headers) > MAX_DELIMITED_COLUMNS:
                    raise ReconcileFailure(
                        "DELIMITED_COLUMN_LIMIT_EXCEEDED",
                        f"import-{side}",
                        f"header exceeds the {MAX_DELIMITED_COLUMNS}-column safety limit",
                    )
                missing = [name for name in columns if name not in headers]
                if missing:
                    raise ReconcileFailure("INPUT_COLUMN_MISSING", f"import-{side}", f"configured column is missing: {missing[0]}")
                positions = {name: index for index, name in enumerate(headers)}
                for values in reader:
                    bounded_lines.finish_record()
                    if len(values) != len(headers):
                        raise ReconcileFailure("DELIMITED_ROW_INVALID", f"import-{side}", f"row {reader.line_num} has an invalid column count")
                    yield reader.line_num, {name: values[positions[name]] for name in columns}
        except (UnicodeError, csv.Error) as exc:
            raise ReconcileFailure("DELIMITED_INVALID", f"import-{side}", "delimited input is malformed") from exc
        return

    try:
        with path.open("r", encoding=encoding, newline="") as source:
            line_no = 0
            while True:
                raw = source.readline(MAX_FIELD_CHARS + 1)
                if raw == "":
                    break
                line_no += 1
                if len(raw) > MAX_FIELD_CHARS:
                    raise ReconcileFailure("JSONL_ROW_TOO_LARGE", f"import-{side}", f"JSONL row {line_no} exceeds the safety limit")
                try:
                    row = json.loads(raw, parse_float=Decimal, parse_constant=reject_json_constant)
                except ValueError as exc:
                    raise ReconcileFailure("JSONL_INVALID", f"import-{side}", f"JSONL row {line_no} is invalid JSON") from exc
                if not isinstance(row, dict):
                    raise ReconcileFailure("JSONL_OBJECT_REQUIRED", f"import-{side}", f"JSONL row {line_no} must be an object")
                missing = [name for name in columns if name not in row]
                if missing:
                    raise ReconcileFailure("INPUT_COLUMN_MISSING", f"import-{side}", f"configured column is missing at row {line_no}: {missing[0]}")
                yield line_no, row
    except UnicodeError as exc:
        raise ReconcileFailure("INPUT_ENCODING_INVALID", f"import-{side}", "input cannot be decoded with the configured encoding") from exc


def normalize_record(row: dict, line_no: int, spec: dict, side: str) -> tuple[bytes, str, str, int]:
    """只保留规范化复合键、比较值和来源行号。"""
    key_parts: list[str] = []
    value_parts: list[str] = []
    projected_bytes = 4

    def append_value(target: list[str], value: str | None) -> None:
        """逐值累计 JSON 字节，在继续规范化后续字段前执行记录上限。"""
        nonlocal projected_bytes
        item_json = canonical_json(value)
        projected_bytes += len(item_json.encode("utf-8")) + int(bool(target))
        if projected_bytes > MAX_NORMALIZED_RECORD_BYTES:
            raise ReconcileFailure(
                "RECORD_TOO_LARGE",
                f"import-{side}",
                f"normalized row {line_no} exceeds the {MAX_NORMALIZED_RECORD_BYTES}-byte safety limit",
            )
        target.append(item_json)

    for mapping in spec["keys"]:
        value = normalize_value(row[mapping[side]], {"type": "text", **mapping["normalize"]}, side)
        if value is None or value == "":
            raise ReconcileFailure("KEY_EMPTY", f"import-{side}", f"normalized key is empty at row {line_no}")
        append_value(key_parts, value)
    for rule in spec["fields"]:
        append_value(value_parts, normalize_value(row[rule[side]], rule, side))
    key_json = f"[{','.join(key_parts)}]"
    values_json = f"[{','.join(value_parts)}]"
    return hashlib.sha256(key_json.encode("utf-8")).digest(), key_json, values_json, line_no


def verify_sqlite_memory_guard() -> None:
    """在隔离子进程中真实超配内存，确认当前 SQLite 会拒绝越过硬堆上限。"""
    global _sqlite_memory_guard_verified
    if _sqlite_memory_guard_verified:
        return
    probe = f"""
import sqlite3
connection = sqlite3.connect(':memory:')
connection.execute('PRAGMA temp_store=MEMORY')
connection.execute('CREATE TEMP TABLE probe(value BLOB)')
connection.execute('PRAGMA hard_heap_limit={SQLITE_MEMORY_PROBE_LIMIT_BYTES}')
try:
    for _ in range({SQLITE_MEMORY_PROBE_ROWS}):
        connection.execute('INSERT INTO probe VALUES (randomblob(1048576))')
except MemoryError:
    raise SystemExit(0)
except sqlite3.DatabaseError as error:
    raise SystemExit(0 if getattr(error, 'sqlite_errorcode', None) == sqlite3.SQLITE_NOMEM else 2)
raise SystemExit(3)
"""
    try:
        completed = subprocess.run(
            [sys.executable, "-c", probe],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ReconcileFailure(
            "SQLITE_MEMORY_GUARD_UNAVAILABLE",
            "preflight",
            "the SQLite memory guard could not be verified",
            5,
        ) from error
    if completed.returncode != 0:
        raise ReconcileFailure(
            "SQLITE_MEMORY_GUARD_UNAVAILABLE",
            "preflight",
            "the SQLite memory guard did not reject a bounded overallocation probe",
            5,
        )
    _sqlite_memory_guard_verified = True


def create_database(path: Path, max_temp_bytes: int = DEFAULT_LIMITS["maxTempBytes"]) -> sqlite3.Connection:
    """创建受磁盘页数和 SQLite 硬堆上限共同约束的暂存数据库。"""
    verify_sqlite_memory_guard()
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA temp_store=MEMORY")
        configured_store = connection.execute("PRAGMA temp_store").fetchone()
        compile_options = {row[0] for row in connection.execute("PRAGMA compile_options").fetchall()}
        connection.execute(f"PRAGMA hard_heap_limit={MAX_SQLITE_HEAP_BYTES}")
        configured_heap = connection.execute("PRAGMA hard_heap_limit").fetchone()
        if (
            configured_store is None
            or configured_store[0] != 2
            or "TEMP_STORE=0" in compile_options
            or configured_heap is None
            or not 0 < configured_heap[0] <= MAX_SQLITE_HEAP_BYTES
        ):
            raise ReconcileFailure(
                "SQLITE_MEMORY_GUARD_UNAVAILABLE",
                "preflight",
                "this SQLite build cannot enforce bounded in-memory temporary storage",
                5,
            )
        page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
        max_pages = max_temp_bytes // page_size
        if max_pages < 1:
            raise ReconcileFailure(
                "TEMP_LIMIT_EXCEEDED",
                "preflight",
                "maxTempBytes is smaller than one SQLite page",
                3,
                "maxTempBytes",
            )
        configured_pages = int(connection.execute(f"PRAGMA max_page_count={max_pages}").fetchone()[0])
        if configured_pages > max_pages:
            raise ReconcileFailure(
                "TEMP_LIMIT_EXCEEDED",
                "preflight",
                "the SQLite working database cannot fit within maxTempBytes",
                3,
                "maxTempBytes",
            )
        connection.executescript(
            """
            PRAGMA journal_mode=OFF;
            PRAGMA synchronous=OFF;
            PRAGMA cache_size=-65536;
            PRAGMA mmap_size=0;
            CREATE TABLE records (
                side INTEGER NOT NULL,
                key_hash BLOB NOT NULL,
                key_json TEXT NOT NULL,
                values_json TEXT NOT NULL,
                line_no INTEGER NOT NULL
            );
            """
        )
    except ReconcileFailure:
        connection.close()
        raise
    except sqlite3.DatabaseError as error:
        connection.close()
        if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
            raise ReconcileFailure(
                "TEMP_LIMIT_EXCEEDED",
                "preflight",
                "the SQLite working database exceeds maxTempBytes",
                3,
                "maxTempBytes",
            ) from error
        raise ReconcileFailure(
            "SQLITE_MEMORY_GUARD_UNAVAILABLE",
            "preflight",
            "this SQLite build cannot enforce bounded in-memory temporary storage",
            5,
        ) from error
    return connection


def import_side(
    connection: sqlite3.Connection,
    database: Path,
    spec: dict,
    side: str,
    side_number: int,
    check: Callable[[], None],
    observe_temp: Callable[[], None],
    processed: dict[str, int],
) -> int:
    """以最多 1000 行且 8 MiB 的批次导入单侧数据；返回逻辑行数。"""
    batch: list[tuple] = []
    batch_bytes = 0
    count = 0
    for line_no, row in iter_rows(spec[side], required_columns(spec, side), side):
        count += 1
        processed[f"{side}Rows"] = count
        if count > spec["limits"]["maxRowsPerSide"]:
            raise ReconcileFailure(
                "ROW_LIMIT_EXCEEDED",
                f"import-{side}",
                f"{side} rows exceed maxRowsPerSide",
                3,
                "maxRowsPerSide",
            )
        key_hash, key_json, values_json, source_line = normalize_record(row, line_no, spec, side)
        record_bytes = len(key_hash) + len(key_json.encode("utf-8")) + len(values_json.encode("utf-8")) + 32
        if batch and batch_bytes + record_bytes > MAX_BATCH_BYTES:
            connection.executemany("INSERT INTO records VALUES (?, ?, ?, ?, ?)", batch)
            connection.commit()
            batch.clear()
            batch_bytes = 0
            observe_temp()
            check()
        batch.append((side_number, key_hash, key_json, values_json, source_line))
        batch_bytes += record_bytes
        if len(batch) == BATCH_SIZE or batch_bytes >= MAX_BATCH_BYTES:
            connection.executemany("INSERT INTO records VALUES (?, ?, ?, ?, ?)", batch)
            connection.commit()
            batch.clear()
            batch_bytes = 0
            observe_temp()
            check()
    if batch:
        connection.executemany("INSERT INTO records VALUES (?, ?, ?, ?, ?)", batch)
        connection.commit()
        observe_temp()
        check()
    return count


def build_counts(connection: sqlite3.Connection, check: Callable[[], None]) -> dict[str, int]:
    """用唯一键集合计算完整业务计数，重复键不会进入一对一比较。"""
    connection.executescript(
        """
        CREATE INDEX records_key ON records(side, key_hash, key_json);
        CREATE TABLE key_counts AS
        SELECT side, key_hash, key_json, COUNT(*) AS row_count, MIN(line_no) AS first_line
        FROM records GROUP BY side, key_hash, key_json;
        CREATE INDEX key_counts_key ON key_counts(side, key_hash, key_json);
        """
    )
    check()

    def scalar(sql: str) -> int:
        value = int(connection.execute(sql).fetchone()[0])
        check()
        return value

    result = {
        "duplicateLeftKeys": scalar("SELECT COUNT(*) FROM key_counts WHERE side=0 AND row_count>1"),
        "duplicateRightKeys": scalar("SELECT COUNT(*) FROM key_counts WHERE side=1 AND row_count>1"),
        "missingRight": scalar(
            """SELECT COUNT(*) FROM key_counts l
               WHERE l.side=0 AND l.row_count=1 AND NOT EXISTS (
                   SELECT 1 FROM key_counts r
                   WHERE r.side=1 AND r.key_hash=l.key_hash AND r.key_json=l.key_json
               )"""
        ),
        "extraRight": scalar(
            """SELECT COUNT(*) FROM key_counts r
               WHERE r.side=1 AND r.row_count=1 AND NOT EXISTS (
                   SELECT 1 FROM key_counts l
                   WHERE l.side=0 AND l.key_hash=r.key_hash AND l.key_json=r.key_json
               )"""
        ),
        "matched": scalar(
            """SELECT COUNT(*) FROM records l
               JOIN records r ON r.side=1 AND r.key_hash=l.key_hash AND r.key_json=l.key_json
               JOIN key_counts lc ON lc.side=0 AND lc.key_hash=l.key_hash AND lc.key_json=l.key_json AND lc.row_count=1
               JOIN key_counts rc ON rc.side=1 AND rc.key_hash=r.key_hash AND rc.key_json=r.key_json AND rc.row_count=1
               WHERE l.side=0 AND l.values_json=r.values_json"""
        ),
        "mismatch": scalar(
            """SELECT COUNT(*) FROM records l
               JOIN records r ON r.side=1 AND r.key_hash=l.key_hash AND r.key_json=l.key_json
               JOIN key_counts lc ON lc.side=0 AND lc.key_hash=l.key_hash AND lc.key_json=l.key_json AND lc.row_count=1
               JOIN key_counts rc ON rc.side=1 AND rc.key_hash=r.key_hash AND rc.key_json=r.key_json AND rc.row_count=1
               WHERE l.side=0 AND l.values_json<>r.values_json"""
        ),
    }
    return result


def detail_queries() -> list[tuple[str, str]]:
    """返回固定类别顺序的查询，类别内按规范化键排序。"""
    return [
        ("duplicate-left", "SELECT key_json,row_count,first_line FROM key_counts WHERE side=0 AND row_count>1 ORDER BY key_json"),
        ("duplicate-right", "SELECT key_json,row_count,first_line FROM key_counts WHERE side=1 AND row_count>1 ORDER BY key_json"),
        (
            "missing-right",
            """SELECT l.key_json,l.line_no FROM records l JOIN key_counts lc
               ON lc.side=0 AND lc.key_hash=l.key_hash AND lc.key_json=l.key_json AND lc.row_count=1
               WHERE l.side=0 AND NOT EXISTS (SELECT 1 FROM key_counts r WHERE r.side=1 AND r.key_hash=l.key_hash AND r.key_json=l.key_json)
               ORDER BY l.key_json""",
        ),
        (
            "extra-right",
            """SELECT r.key_json,r.line_no FROM records r JOIN key_counts rc
               ON rc.side=1 AND rc.key_hash=r.key_hash AND rc.key_json=r.key_json AND rc.row_count=1
               WHERE r.side=1 AND NOT EXISTS (SELECT 1 FROM key_counts l WHERE l.side=0 AND l.key_hash=r.key_hash AND l.key_json=r.key_json)
               ORDER BY r.key_json""",
        ),
        (
            "mismatch",
            """SELECT l.key_json,l.line_no,r.line_no,l.values_json,r.values_json FROM records l
               JOIN records r ON r.side=1 AND r.key_hash=l.key_hash AND r.key_json=l.key_json
               JOIN key_counts lc ON lc.side=0 AND lc.key_hash=l.key_hash AND lc.key_json=l.key_json AND lc.row_count=1
               JOIN key_counts rc ON rc.side=1 AND rc.key_hash=r.key_hash AND rc.key_json=r.key_json AND rc.row_count=1
               WHERE l.side=0 AND l.values_json<>r.values_json ORDER BY l.key_json""",
        ),
    ]


def detail_from_row(kind: str, row: tuple, fields: list[dict]) -> dict:
    """将 SQL 投影转换为最小差异明细，不复制完整原始记录。"""
    key = json.loads(row[0])
    if kind.startswith("duplicate"):
        side = "left" if kind.endswith("left") else "right"
        return {"type": kind, "key": key, f"{side}Line": row[2], "rowCount": row[1]}
    if kind == "missing-right":
        return {"type": kind, "key": key, "leftLine": row[1]}
    if kind == "extra-right":
        return {"type": kind, "key": key, "rightLine": row[1]}
    left_values = json.loads(row[3])
    right_values = json.loads(row[4])
    changed = [
        {
            "field": rule["left"],
            "leftColumn": rule["left"],
            "rightColumn": rule["right"],
            "left": left_values[index],
            "right": right_values[index],
        }
        for index, rule in enumerate(fields)
        if left_values[index] != right_values[index]
    ]
    return {
        "type": kind,
        "key": key,
        "leftLine": row[1],
        "rightLine": row[2],
        "changedFields": changed,
    }


def write_details(
    connection: sqlite3.Connection,
    path: Path,
    fields: list[dict],
    maximum: int,
    check: Callable[[], None],
) -> int:
    """按稳定顺序流式写出不超过上限的差异行。"""
    written = 0
    with path.open("w", encoding="utf-8", newline="\n") as target:
        for kind, sql in detail_queries():
            if written >= maximum:
                break
            for row in connection.execute(sql):
                target.write(canonical_json(detail_from_row(kind, row, fields)) + "\n")
                written += 1
                if written >= maximum:
                    break
            check()
    return written


def cleanup_output(output: Path) -> None:
    """失败时只移除本工具命名的产物，避免触碰并发创建的无关文件。"""
    names = {
        "report.json",
        "differences.jsonl",
        "differences.jsonl.tmp",
        ".work.sqlite3",
        ".work.sqlite3-journal",
        ".work.sqlite3-wal",
        ".work.sqlite3-shm",
    }
    for path in (output / name for name in names):
        if path.is_file():
            path.unlink()
    for path in output.glob("etilqs_*"):
        if path.is_file():
            path.unlink()


def write_json(path: Path, value: dict) -> None:
    """以 UTF-8 和稳定缩进写入审计 JSON。"""
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def run_reconciliation(spec_path: Path, output: Path) -> dict:
    """执行完整对账；输入只读，成功报告最后落盘。"""
    started_wall = utc_now()
    started = time.monotonic()
    output = output.resolve()
    if not output.parent.is_dir():
        raise ReconcileFailure("OUTPUT_PARENT_INVALID", "preflight", "output parent directory does not exist")
    try:
        output.mkdir()
    except FileExistsError as error:
        raise ReconcileFailure("OUTPUT_EXISTS", "preflight", "output directory already exists") from error
    except OSError as error:
        raise ReconcileFailure("OUTPUT_CREATE_FAILED", "preflight", "output directory cannot be created", 5) from error
    spec: dict | None = None
    connection: sqlite3.Connection | None = None
    database = output / ".work.sqlite3"
    processed = {"leftRows": 0, "rightRows": 0}
    peak_temp = 0

    try:
        spec = load_spec(spec_path)
        limits = spec["limits"]

        def check_runtime() -> None:
            if time.monotonic() - started > limits["maxRuntimeSeconds"]:
                raise ReconcileFailure("RUNTIME_LIMIT_EXCEEDED", "runtime", "runtime exceeds maxRuntimeSeconds", 3, "maxRuntimeSeconds")

        def observe_temp() -> None:
            nonlocal peak_temp
            current = temp_bytes(database)
            peak_temp = max(peak_temp, current)
            if current > limits["maxTempBytes"]:
                raise ReconcileFailure("TEMP_LIMIT_EXCEEDED", "import", "temporary storage exceeds maxTempBytes", 3, "maxTempBytes")

        snapshots = {side: file_snapshot(spec[side]["path"]) for side in ("left", "right")}
        hashes = {side: hash_file(spec[side]["path"], check_runtime) for side in ("left", "right")}
        connection = create_database(database, limits["maxTempBytes"])
        sqlite_limit_error: ReconcileFailure | None = None

        def sqlite_progress() -> int:
            """在 SQLite 内部长查询期间执行同一时间和临时空间保护。"""
            nonlocal sqlite_limit_error
            try:
                check_runtime()
                observe_temp()
            except ReconcileFailure as error:
                sqlite_limit_error = error
                return 1
            return 0

        connection.set_progress_handler(sqlite_progress, 10_000)
        try:
            processed["leftRows"] = import_side(connection, database, spec, "left", 0, check_runtime, observe_temp, processed)
            processed["rightRows"] = import_side(connection, database, spec, "right", 1, check_runtime, observe_temp, processed)
            counts = build_counts(connection, check_runtime)
            observe_temp()
            counts = {"leftRows": processed["leftRows"], "rightRows": processed["rightRows"], **counts}
            total_differences = sum(
                counts[name]
                for name in ("mismatch", "missingRight", "extraRight", "duplicateLeftKeys", "duplicateRightKeys")
            )
            details_temp = output / "differences.jsonl.tmp"
            written = write_details(connection, details_temp, spec["fields"], limits["maxOutputRows"], check_runtime)
        except sqlite3.OperationalError as error:
            if sqlite_limit_error is not None:
                raise sqlite_limit_error from error
            if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
                raise ReconcileFailure(
                    "TEMP_LIMIT_EXCEEDED",
                    "runtime",
                    "temporary storage exceeds maxTempBytes",
                    3,
                    "maxTempBytes",
                ) from error
            if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_NOMEM:
                raise ReconcileFailure(
                    "MEMORY_LIMIT_EXCEEDED",
                    "runtime",
                    "SQLite memory exceeds the fixed safety limit",
                    3,
                    "sqliteHeapBytes",
                ) from error
            raise
        finally:
            connection.set_progress_handler(None, 0)
        final_hashes = {side: hash_file(spec[side]["path"], check_runtime) for side in ("left", "right")}
        unchanged = all(
            file_snapshot(spec[side]["path"]) == snapshots[side] and final_hashes[side] == hashes[side]
            for side in ("left", "right")
        )
        if not unchanged:
            raise ReconcileFailure("INPUT_CHANGED", "finalize", "an input changed during reconciliation", 5)
        connection.close()
        connection = None
        cleanup_database = database
        if cleanup_database.exists():
            cleanup_database.unlink()
        os.replace(details_temp, output / "differences.jsonl")
        elapsed = time.monotonic() - started
        report = {
            "version": VERSION,
            "status": "complete",
            "startedAt": started_wall,
            "completedAt": utc_now(),
            "specSha256": spec["specSha256"],
            "inputs": {
                side: {
                    "displayName": spec[side]["path"].name,
                    "sha256": hashes[side],
                    "bytes": snapshots[side]["size"],
                    "rows": processed[f"{side}Rows"],
                    "columns": required_columns(spec, side),
                }
                for side in ("left", "right")
            },
            "counts": counts,
            "limits": limits,
            "resources": {
                "elapsedSeconds": round(elapsed, 6),
                "peakTempBytes": peak_temp,
                "sqliteHeapLimitBytes": MAX_SQLITE_HEAP_BYTES,
            },
            "output": {
                "totalDifferences": total_differences,
                "writtenRows": written,
                "truncated": written < total_differences,
            },
            "inputsUnchanged": True,
        }
        write_json(output / "report.json", report)
        return report
    except ReconcileFailure as error:
        error.processed_counts = dict(processed)
        raise
    except KeyboardInterrupt as exc:
        error = ReconcileFailure("CANCELLED", "runtime", "reconciliation was cancelled", 4)
        error.processed_counts = dict(processed)
        raise error from exc
    except MemoryError as exc:
        error = ReconcileFailure(
            "MEMORY_LIMIT_EXCEEDED",
            "runtime",
            "process memory allocation failed within the fixed record and SQLite guards",
            3,
            "processMemory",
        )
        error.processed_counts = dict(processed)
        raise error from exc
    finally:
        if connection is not None:
            connection.close()


def failure_payload(error: ReconcileFailure) -> dict:
    """生成不含记录值的失败报告。"""
    return {
        "version": VERSION,
        "status": "failed",
        "stage": error.stage,
        "code": error.code,
        "error": str(error),
        "processedCounts": error.processed_counts,
        "triggeredLimit": error.triggered_limit,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析唯一公开命令行接口。"""
    parser = argparse.ArgumentParser(description="Reconcile two local CSV, TSV, or JSONL files")
    parser.add_argument("--spec", required=True, type=Path, help="path to the confirmed JSON specification")
    parser.add_argument("--output", required=True, type=Path, help="new output directory")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """运行 CLI，并确保失败目录中只保留 failure.json。"""
    args = parse_args(argv)
    output = args.output.resolve()
    try:
        report = run_reconciliation(args.spec, output)
        counts = report["counts"]
        print(
            f"OK matched={counts['matched']} differences={report['output']['totalDifferences']} output={output}"
        )
        return 0
    except ReconcileFailure as error:
        if output.exists() and output.is_dir() and error.code not in {"OUTPUT_EXISTS", "OUTPUT_CREATE_FAILED"}:
            cleanup_output(output)
            write_json(output / "failure.json", failure_payload(error))
        print(f"ERROR {error.code} [{error.stage}]: {error}", file=sys.stderr)
        return error.exit_code
    except Exception as error:  # 未预期异常不回显输入值，只暴露异常类型供定位。
        runtime_error = ReconcileFailure("RUNTIME_FAILED", "runtime", f"unexpected runtime failure: {type(error).__name__}", 5)
        if output.exists() and output.is_dir():
            cleanup_output(output)
            write_json(output / "failure.json", failure_payload(runtime_error))
        print(f"ERROR {runtime_error.code} [{runtime_error.stage}]: {runtime_error}", file=sys.stderr)
        return runtime_error.exit_code


if __name__ == "__main__":
    raise SystemExit(main())

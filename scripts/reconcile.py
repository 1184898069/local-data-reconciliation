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
import sys
import time
from typing import Callable, Iterator


VERSION = "1.0.0"
BATCH_SIZE = 1_000
MAX_SPEC_BYTES = 1024 * 1024
MAX_FIELD_CHARS = 8 * 1024 * 1024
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


def canonical_json(value: object) -> str:
    """用固定 JSON 形式保存键和值，保证比较与输出顺序可重复。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def utc_now() -> str:
    """返回便于审计的 UTC 时间。"""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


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
    field_type = rule.get("type", "text")
    if field_type == "text":
        return text_value(value, rule)
    null_probe = text_value(value, {"trim": True, "nullValues": rule.get("nullValues", [])})
    if null_probe is None:
        return None
    if field_type == "decimal":
        try:
            number = Decimal(null_probe)
            if not number.is_finite():
                raise InvalidOperation
            if "scale" in rule:
                scale = rule["scale"]
                quantum = Decimal(1).scaleb(-scale)
                digits = len(number.as_tuple().digits) + abs(number.adjusted()) + scale + 4
                with localcontext() as context:
                    context.prec = max(28, digits)
                    number = number.quantize(quantum, rounding=ROUND_HALF_EVEN)
                return f"{number:.{scale}f}"
            if number == 0:
                return "0"
            return format(number.normalize(), "f")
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
    """统计 SQLite 主文件及可能的日志文件大小。"""
    return sum(path.stat().st_size for path in database.parent.glob(f"{database.name}*") if path.is_file())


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
    """逐条解析 CSV、TSV 或 JSONL，并验证所有配置列存在。"""
    path = file_spec["path"]
    encoding = file_spec["encoding"]
    format_name = file_spec["format"]
    if format_name in {"csv", "tsv"}:
        csv.field_size_limit(MAX_FIELD_CHARS)
        try:
            with path.open("r", encoding=encoding, newline="") as source:
                reader = csv.DictReader(source, delimiter="," if format_name == "csv" else "\t")
                headers = reader.fieldnames
                if not headers or any(not name for name in headers) or len(headers) != len(set(headers)):
                    raise ReconcileFailure("DELIMITED_HEADER_INVALID", f"import-{side}", "header is empty or contains duplicate columns")
                missing = [name for name in columns if name not in headers]
                if missing:
                    raise ReconcileFailure("INPUT_COLUMN_MISSING", f"import-{side}", f"configured column is missing: {missing[0]}")
                for row in reader:
                    if None in row or any(row[name] is None for name in columns):
                        raise ReconcileFailure("DELIMITED_ROW_INVALID", f"import-{side}", f"row {reader.line_num} has an invalid column count")
                    yield reader.line_num, row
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
                    row = json.loads(raw)
                except json.JSONDecodeError as exc:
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
    key: list[str] = []
    for mapping in spec["keys"]:
        value = normalize_value(row[mapping[side]], {"type": "text", **mapping["normalize"]}, side)
        if value is None or value == "":
            raise ReconcileFailure("KEY_EMPTY", f"import-{side}", f"normalized key is empty at row {line_no}")
        key.append(value)
    values = [normalize_value(row[rule[side]], rule, side) for rule in spec["fields"]]
    key_json = canonical_json(key)
    return hashlib.sha256(key_json.encode("utf-8")).digest(), key_json, canonical_json(values), line_no


def create_database(path: Path) -> sqlite3.Connection:
    """创建单一磁盘暂存表；SQLite 取代自制外部排序。"""
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        PRAGMA journal_mode=OFF;
        PRAGMA synchronous=OFF;
        PRAGMA temp_store=FILE;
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
    """以固定 1000 行批次导入单侧数据；返回成功导入的逻辑行数。"""
    batch: list[tuple] = []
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
        batch.append((side_number, key_hash, key_json, values_json, source_line))
        if len(batch) == BATCH_SIZE:
            connection.executemany("INSERT INTO records VALUES (?, ?, ?, ?, ?)", batch)
            connection.commit()
            batch.clear()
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
    """失败时移除本工具可能创建的成功或临时文件。"""
    for name in ("report.json", "differences.jsonl", "differences.jsonl.tmp", ".work.sqlite3", ".work.sqlite3-journal", ".work.sqlite3-wal", ".work.sqlite3-shm"):
        path = output / name
        if path.exists():
            path.unlink()


def write_json(path: Path, value: dict) -> None:
    """以 UTF-8 和稳定缩进写入审计 JSON。"""
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def run_reconciliation(spec_path: Path, output: Path) -> dict:
    """执行完整对账；输入只读，成功报告最后落盘。"""
    started_wall = utc_now()
    started = time.monotonic()
    output = output.resolve()
    if output.exists():
        raise ReconcileFailure("OUTPUT_EXISTS", "preflight", "output directory already exists")
    if not output.parent.is_dir():
        raise ReconcileFailure("OUTPUT_PARENT_INVALID", "preflight", "output parent directory does not exist")
    output.mkdir()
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
        connection = create_database(database)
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
        unchanged = all(file_snapshot(spec[side]["path"]) == snapshots[side] for side in ("left", "right"))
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
            "resources": {"elapsedSeconds": round(elapsed, 6), "peakTempBytes": peak_temp},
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
        if output.exists() and output.is_dir() and error.code != "OUTPUT_EXISTS":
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

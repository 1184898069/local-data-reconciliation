#!/usr/bin/env python3
"""生成有界合成数据，运行对账，并保存机器相关的规模证据。"""

from __future__ import annotations

import argparse
import csv
import ctypes
import ctypes.wintypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
RECONCILE = ROOT / "scripts" / "reconcile.py"


def utc_now() -> str:
    """返回统一的 UTC 证据时间。"""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def hash_file(path: Path) -> str:
    """分块计算合成输入哈希，避免评测器自身占用大内存。"""
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def generate_inputs(root: Path, rows: int) -> tuple[Path, Path, Path, float]:
    """逐行生成固定差异：一个缺失、一个额外和一个字段不一致。"""
    started = time.monotonic()
    left = root / "left.csv"
    right = root / "right.jsonl"
    with left.open("w", encoding="utf-8", newline="", buffering=1024 * 1024) as target:
        writer = csv.writer(target, lineterminator="\n")
        writer.writerow(("id", "amount", "status"))
        for index in range(rows):
            writer.writerow((index, "1.00", "paid"))
    with right.open("w", encoding="utf-8", newline="\n", buffering=1024 * 1024) as target:
        for index in range(rows):
            if index == rows - 3:
                continue
            amount = "2.00" if index == rows - 2 else "1.00"
            target.write(json.dumps({"id": str(index), "amount": amount, "status": "paid"}, separators=(",", ":")) + "\n")
        target.write(json.dumps({"id": str(rows), "amount": "1.00", "status": "paid"}, separators=(",", ":")) + "\n")
    spec = root / "spec.json"
    spec.write_text(
        json.dumps(
            {
                "left": {"path": str(left), "format": "csv", "encoding": "utf-8"},
                "right": {"path": str(right), "format": "jsonl", "encoding": "utf-8"},
                "keys": [{"left": "id", "right": "id"}],
                "fields": [
                    {"left": "amount", "right": "amount", "type": "decimal", "scale": 2},
                    {"left": "status", "right": "status", "type": "text", "casefold": True},
                ],
                "limits": {
                    "maxInputBytesPerSide": 2 * 1024**3,
                    "maxRowsPerSide": rows + 1,
                    "maxTempBytes": 10 * 1024**3,
                    "maxOutputRows": 10,
                    "maxRuntimeSeconds": 3600,
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return left, right, spec, time.monotonic() - started


def windows_peak_rss(pid: int) -> int:
    """通过 Windows 进程 API 读取子进程峰值工作集。"""
    class ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.wintypes.DWORD),
            ("PageFaultCount", ctypes.wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    handle = kernel32.OpenProcess(0x0400 | 0x0010, False, pid)
    if not handle:
        return 0
    try:
        counters = ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return 0
        return int(counters.PeakWorkingSetSize)
    finally:
        kernel32.CloseHandle(handle)


def linux_peak_rss(pid: int) -> int:
    """从 procfs 读取 Linux 子进程峰值常驻内存。"""
    try:
        content = Path(f"/proc/{pid}/status").read_text(encoding="ascii")
    except OSError:
        return 0
    for key in ("VmHWM:", "VmRSS:"):
        for line in content.splitlines():
            if line.startswith(key):
                return int(line.split()[1]) * 1024
    return 0


def peak_rss(pid: int) -> int:
    """在 Windows 或 Linux 上采样子进程峰值内存。"""
    if os.name == "nt":
        return windows_peak_rss(pid)
    if sys.platform.startswith("linux"):
        return linux_peak_rss(pid)
    return 0


def scratch_bytes(output: Path) -> int:
    """统计对账子进程当前数据库及排序临时文件大小。"""
    outputs = {"report.json", "differences.jsonl", "differences.jsonl.tmp", "failure.json"}
    return sum(path.stat().st_size for path in output.iterdir() if path.is_file() and path.name not in outputs)


def run_evaluation(rows: int) -> dict:
    """执行一次隔离评测并返回无需保留大夹具的汇总证据。"""
    if rows < 4:
        raise ValueError("rows must be at least 4")
    with tempfile.TemporaryDirectory(prefix="local-reconciliation-eval-") as temp:
        root = Path(temp)
        left, right, spec, generation_seconds = generate_inputs(root, rows)
        output = root / "reconciliation-output"
        hashes_before = {"left": hash_file(left), "right": hash_file(right)}
        input_bytes = {"left": left.stat().st_size, "right": right.stat().st_size}
        command = [sys.executable, str(RECONCILE), "--spec", str(spec), "--output", str(output)]
        started = time.monotonic()
        process = subprocess.Popen(command, cwd=ROOT, text=True, encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        observed_rss = 0
        observed_temp = 0
        while process.poll() is None:
            observed_rss = max(observed_rss, peak_rss(process.pid))
            observed_temp = max(observed_temp, scratch_bytes(output) if output.exists() else 0)
            time.sleep(0.05)
        observed_rss = max(observed_rss, peak_rss(process.pid))
        process.communicate()
        elapsed = time.monotonic() - started
        report_path = output / "report.json"
        report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
        hashes_after = {"left": hash_file(left), "right": hash_file(right)}
        expected_counts = {
            "leftRows": rows,
            "rightRows": rows,
            "matched": rows - 2,
            "mismatch": 1,
            "missingRight": 1,
            "extraRight": 1,
            "duplicateLeftKeys": 0,
            "duplicateRightKeys": 0,
        }
        actual_counts = report.get("counts", {})
        actual_output = report.get("output", {})
        report_temp = report.get("resources", {}).get("peakTempBytes", 0)
        return {
            "runnerVersion": 1,
            "recordedAt": utc_now(),
            "rowsPerSide": rows,
            "inputBytes": {**input_bytes, "total": sum(input_bytes.values())},
            "generationSeconds": round(generation_seconds, 6),
            "elapsedSeconds": round(elapsed, 6),
            "peakRssBytes": observed_rss,
            "peakTempBytes": max(observed_temp, report_temp),
            "expectedCounts": expected_counts,
            "actualCounts": actual_counts,
            "actualOutput": actual_output,
            "expectedCountsMatch": actual_counts == expected_counts,
            "inputHashesUnchanged": hashes_before == hashes_after,
            "inputHashes": hashes_before,
            "toolExitCode": process.returncode,
            "toolVersion": report.get("version"),
            "pythonVersion": platform.python_version(),
            "platform": platform.platform(),
        }


def parse_args() -> argparse.Namespace:
    """解析行数与证据输出路径。"""
    parser = argparse.ArgumentParser(description="Run a bounded synthetic reconciliation evaluation")
    parser.add_argument("--rows", type=int, default=1_000_000)
    parser.add_argument("--output", type=Path, required=True)
    return parser.parse_args()


def main() -> int:
    """写入证据，并在计数、哈希或测量缺失时返回失败。"""
    args = parse_args()
    try:
        evidence = run_evaluation(args.rows)
    except (OSError, ValueError) as error:
        print(f"evaluation failed: {error}", file=sys.stderr)
        return 2
    args.output.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    passed = (
        evidence["toolExitCode"] == 0
        and evidence["expectedCountsMatch"]
        and evidence["inputHashesUnchanged"]
        and evidence["peakRssBytes"] > 0
        and evidence["peakTempBytes"] > 0
    )
    print(f"rows={args.rows} passed={str(passed).lower()} evidence={args.output}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())

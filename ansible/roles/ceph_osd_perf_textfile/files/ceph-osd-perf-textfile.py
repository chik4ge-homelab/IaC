#!/usr/bin/env python3
"""Export a small, local OSD perf-counter allowlist to node_exporter's textfile collector."""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any


def atomic_replace(path: Path, content: str, mode: int = 0o640) -> None:
    """Write a sibling temp file then atomically replace the target."""
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
        os.chmod(temp_name, mode)
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def read_perf_group(ceph_bin: str, socket_path: str, group: str, timeout: float) -> dict[str, Any]:
    completed = subprocess.run(
        [ceph_bin, "--admin-daemon", socket_path, "perf", "dump", group],
        capture_output=True,
        check=False,
        text=True,
        timeout=timeout,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "no command output").strip()[-240:]
        raise RuntimeError(f"admin socket perf dump {group!r} failed: {detail}")
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"admin socket perf dump {group!r} returned invalid JSON") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get(group), dict):
        raise RuntimeError(f"admin socket perf dump {group!r} did not return its expected group")
    return payload[group]


def numeric_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise RuntimeError(f"{name} was not a finite number")
    result = int(value)
    if result < 0 or result != value:
        raise RuntimeError(f"{name} was not a non-negative integer")
    return result


def numeric_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise RuntimeError(f"{name} was not a finite number")
    result = float(value)
    if result < 0:
        raise RuntimeError(f"{name} was negative")
    return result


def perf_summary(group: dict[str, Any], key: str) -> tuple[int, float]:
    item = group.get(key)
    if not isinstance(item, dict) or "avgcount" not in item or "sum" not in item:
        raise RuntimeError(f"RocksDB summary {key!r} was missing")
    return (
        numeric_int(item["avgcount"], f"{key}.avgcount"),
        numeric_float(item["sum"], f"{key}.sum"),
    )


def fmt_number(value: int | float) -> str:
    if isinstance(value, int):
        return str(value)
    return format(value, ".17g")


def metric_line(name: str, labels: str, value: int | float) -> str:
    return f"{name}{{{labels}}} {fmt_number(value)}"


def add_metric(lines: list[str], name: str, help_text: str, metric_type: str, labels: str, value: int | float) -> None:
    lines.extend((f"# HELP {name} {help_text}", f"# TYPE {name} {metric_type}", metric_line(name, labels, value)))


def add_summary_pair(
    lines: list[str], base: str, help_text: str, labels: str, count: int, total_seconds: float
) -> None:
    add_metric(lines, f"{base}_sum", f"{help_text} Total", "counter", labels, total_seconds)
    add_metric(lines, f"{base}_count", f"{help_text} Count", "counter", labels, count)


def status_metrics(labels: str, attempt: float, last_success: float, success: bool) -> list[str]:
    lines: list[str] = []
    add_metric(
        lines,
        "ceph_osd_perf_textfile_collection_success",
        "Whether the latest local OSD admin-socket collection succeeded.",
        "gauge",
        labels,
        1 if success else 0,
    )
    add_metric(
        lines,
        "ceph_osd_perf_textfile_collection_timestamp_seconds",
        "Unix time when the latest local OSD admin-socket collection was attempted.",
        "gauge",
        labels,
        attempt,
    )
    add_metric(
        lines,
        "ceph_osd_perf_textfile_last_success_timestamp_seconds",
        "Unix time of the latest successful local OSD admin-socket collection, or zero if none succeeded.",
        "gauge",
        labels,
        last_success,
    )
    return lines


def collect(args: argparse.Namespace) -> int:
    if not re.fullmatch(r"[0-9]+", args.osd_id):
        raise RuntimeError("OSD id must contain only decimal digits")
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+", args.host):
        raise RuntimeError("host label contains unsupported characters")

    labels = f'cluster="rook-ceph",ceph_daemon="osd.{args.osd_id}"'
    now = time.time()
    try:
        last_success = float(args.state.read_text(encoding="ascii").strip())
        if not math.isfinite(last_success) or last_success < 0:
            last_success = 0.0
    except (OSError, ValueError):
        last_success = 0.0

    try:
        rocksdb = read_perf_group(args.ceph_bin, args.socket, "rocksdb", args.timeout)
        slow_ops = read_perf_group(args.ceph_bin, args.socket, "osd-slow-ops", args.timeout)

        compact = numeric_int(rocksdb.get("compact"), "rocksdb.compact")
        compact_running = numeric_int(rocksdb.get("compact_running"), "rocksdb.compact_running")
        compact_completed = numeric_int(rocksdb.get("compact_completed"), "rocksdb.compact_completed")
        compact_queue_len = numeric_int(rocksdb.get("compact_queue_len"), "rocksdb.compact_queue_len")
        compact_lasted = numeric_float(rocksdb.get("compact_lasted"), "rocksdb.compact_lasted")
        compact_queue_merge = numeric_int(rocksdb.get("compact_queue_merge"), "rocksdb.compact_queue_merge")
        slow_ops_count = numeric_int(slow_ops.get("slow_ops_count"), "osd-slow-ops.slow_ops_count")

        submit_count, submit_sum = perf_summary(rocksdb, "submit_latency")
        sync_count, sync_sum = perf_summary(rocksdb, "submit_sync_latency")
        write_delay_count, write_delay_sum = perf_summary(rocksdb, "rocksdb_write_delay_time")

        lines = status_metrics(labels, now, now, True)
        add_metric(lines, "ceph_osd_slow_ops_total", "Cumulative OSD operations taking over ten seconds.", "counter", labels, slow_ops_count)
        add_metric(lines, "ceph_rocksdb_compact", "Compactions.", "counter", labels, compact)
        add_metric(lines, "ceph_rocksdb_compact_running", "Running compactions.", "counter", labels, compact_running)
        add_metric(lines, "ceph_rocksdb_compact_completed", "Completed compactions.", "counter", labels, compact_completed)
        add_metric(lines, "ceph_rocksdb_compact_queue_len", "Length of compaction queue.", "gauge", labels, compact_queue_len)
        add_metric(lines, "ceph_rocksdb_compact_lasted", "Last completed compaction duration in seconds.", "gauge", labels, compact_lasted)
        add_metric(lines, "ceph_rocksdb_compact_queue_merge", "Mergings of ranges in compaction queue.", "counter", labels, compact_queue_merge)
        add_summary_pair(lines, "ceph_rocksdb_submit_latency", "Submit Latency", labels, submit_count, submit_sum)
        add_summary_pair(lines, "ceph_rocksdb_submit_sync_latency", "Submit Sync Latency", labels, sync_count, sync_sum)
        add_summary_pair(lines, "ceph_rocksdb_rocksdb_write_delay_time", "Rocksdb write delay time", labels, write_delay_count, write_delay_sum)

        atomic_replace(args.state, f"{now:.6f}\n")
    except Exception as exc:  # one failed group must not leave old counter samples looking current
        print(f"Ceph OSD textfile collection failed for {args.host} osd.{args.osd_id}: {exc}", file=sys.stderr)
        lines = status_metrics(labels, now, last_success, False)

    try:
        atomic_replace(args.output, "\n".join(lines) + "\n")
    except OSError as exc:
        print(f"Could not atomically publish OSD textfile metrics {args.output}: {exc}", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--osd-id", required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--socket", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--ceph-bin", default="/usr/bin/ceph")
    parser.add_argument("--timeout", type=float, default=3.0)
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    return collect(args)


if __name__ == "__main__":
    raise SystemExit(main())


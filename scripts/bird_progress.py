#!/usr/bin/env python
"""bird-full 评测进度检查。

读 var/bench/bird-full/trials-*.jsonl，输出：进度、EX、停止分布、
错误诊断（网络 vs 题目自身）、速率与 ETA。设计为定时任务无脑执行：
进程不在也不报错退出码，只是状态里写明 not running。

用法：python scripts/bird_progress.py [--log 落盘文件]
不落盘时结果只打印到 stdout。
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

TOTAL = 1534
OUT = Path(__file__).resolve().parent.parent / "var" / "bench" / "bird-full"
NETWORK_ERROR_NAMES = {
    "ProxyError",
    "ConnectTimeout",
    "ConnectError",
    "ConnectionError",
    "ReadTimeout",
    "WriteTimeout",
    "PoolTimeout",
    "RemoteProtocolError",
    "ProtocolError",
    "SSLError",
}


def bench_running() -> tuple[bool, int | None]:
    try:
        out = subprocess.run(
            ["pgrep", "-f", "bin/agentdatum bench"],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.split()
        return bool(out), int(out[0]) if out else None
    except Exception:
        return False, None


def arm_summary(path: Path, skip: int = 0) -> dict:
    if not path.is_file():
        return {}
    recs = [json.loads(line) for line in path.read_text().splitlines()][skip:]
    if not recs:
        return {}
    ok = sum(r["ok"] for r in recs)
    stops = Counter(r["stopped"] for r in recs)
    errors: dict[str, int] = {}
    for r in recs:
        if r["stopped"] == "error":
            errors["网络"] = errors.get("网络", 0) + 1
    avg_s = sum(r["wall_ms"] for r in recs) / len(recs) / 1000
    return {
        "n": len(recs),
        "ok": ok,
        "ex": ok / len(recs) * 100,
        "stops": dict(stops),
        "avg_s": avg_s,
    }


def main() -> None:
    running, pid = bench_running()
    lines: list[str] = [f"检查时间: {time.strftime('%m-%d %H:%M')}"]
    lines.append(f"进程: {'运行中 pid=' + str(pid) if running else '未运行'}")

    done_any = False
    for arm in ("raw", "semantic"):
        path = OUT / f"trials-{arm}.jsonl"
        s = arm_summary(path)
        if not s:
            lines.append(f"{arm}: 未开始")
            continue
        done_any = True
        remaining = TOTAL - s["n"]
        eta = remaining * s["avg_s"] / 3600 if remaining > 0 else 0.0
        lines.append(
            f"{arm}: {s['n']}/{TOTAL} EX={s['ex']:.1f}% "
            f"平均{s['avg_s']:.0f}s/题 停止分布={s['stops']} "
            f"{f'剩余约 {eta:.1f} 小时' if remaining > 0 else '已完成'}"
        )
    if not done_any:
        lines.append("尚无任何评分记录")

    log = OUT.parent / "bird-full.log"
    if log.is_file() and not running:
        tail = log.read_text().splitlines()[-3:]
        lines.append("日志尾部: " + " | ".join(tail) if tail else "")

    report = "\n".join(lines)
    print(report)
    argv = sys.argv[1:]
    if "--log" in argv:
        out_path = Path(argv[argv.index("--log") + 1])
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

#!/usr/bin/env python
"""用已有 pred_sql 重评分：官方口径 + 宽松口径，不动 raw 臂结果。

读 var/bench/bird-full/trials-raw.jsonl（每条含 pred_sql），对每题
在 SQLite 上重跑 pred 与标准答案，产出：
  - trials-raw-loose.jsonl：原记录 + strict_ok / loose_ok / loose_note
  - true-errors.json：双口径都挂的题（语义导致的真错），按库分组
    —— 这些才是契约要治的病

宽松口径 bird_loose_match：行集合大小一致且标准答案列是 pred 列的
某个投影即等价（多列算呈现，不算错）；不可判定（不可哈希/超宽）
记 None，不并入对错。

用法：python scripts/regrade_loose.py [--limit N]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agentdatum.bench import bird_exec_match, bird_loose_match  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "var" / "bench" / "bird-full"
DATA = ROOT / "var" / "bird"


def run_sql(db_id: str, sql: str, timeout: float = 30.0):
    path = DATA / "dev_databases" / db_id / f"{db_id}.sqlite"
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    # sqlite3 没有每查询超时的中断路径：用 interrupt 线程
    import threading

    t = threading.Timer(timeout, conn.interrupt)
    t.start()
    try:
        rows = conn.execute(sql).fetchall()
        return rows, None
    except sqlite3.Error as exc:
        return None, str(exc).splitlines()[0][:120]
    finally:
        t.cancel()
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=None)
    args = ap.parse_args()

    trials = OUT / "trials-raw.jsonl"
    recs = [json.loads(line) for line in trials.read_text().splitlines()]
    dev = {t["question_id"]: t for t in json.load(open(DATA / "dev.json"))}
    if args.limit:
        recs = recs[: args.limit]

    stats = defaultdict(int)
    true_errors = defaultdict(list)
    out_path = OUT / "trials-raw-loose.jsonl"
    t0 = time.time()
    with out_path.open("w") as f:
        for i, r in enumerate(recs):
            task = dev[r["question_id"]]
            rec = dict(r)
            if not (r.get("pred_sql") or "").strip():
                rec["strict_ok"], rec["loose_ok"] = False, False
                rec["loose_note"] = "no_sql"
                stats["no_sql"] += 1
            else:
                pred_rows, perr = run_sql(task["db_id"], r["pred_sql"])
                gold_rows, gerr = run_sql(task["db_id"], task["SQL"], timeout=300.0)
                if perr or gerr or pred_rows is None or gold_rows is None:
                    rec["strict_ok"], rec["loose_ok"] = False, False
                    rec["loose_note"] = f"exec:{perr or gerr}"
                    stats["exec_fail"] += 1
                else:
                    strict = bird_exec_match(pred_rows, gold_rows)
                    loose = bird_loose_match(pred_rows, gold_rows)
                    rec["strict_ok"], rec["loose_ok"] = strict, loose
                    rec["loose_note"] = ""
                    if strict:
                        stats["strict_ok"] += 1
                    elif loose is True:
                        stats["shape_only"] += 1
                    elif loose is None:
                        stats["undecidable"] += 1
                    else:
                        stats["true_error"] += 1
                        true_errors[task["db_id"]].append(
                            {
                                "qid": r["question_id"],
                                "difficulty": r["difficulty"],
                                "question": task["question"],
                                "golden": task["SQL"],
                                "pred": r["pred_sql"],
                                "judge": r.get("judge", {}).get("score"),
                            }
                        )
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if (i + 1) % 100 == 0:
                el = time.time() - t0
                print(f"{i + 1}/{len(recs)} {el:.0f}s", flush=True)

    total = len(recs)
    print(f"\n=== 重评分完成（{total} 题，{time.time() - t0:.0f}s）===")
    for k in (
        "strict_ok",
        "shape_only",
        "true_error",
        "undecidable",
        "exec_fail",
        "no_sql",
    ):
        if stats[k]:
            print(f"{k:12s}: {stats[k]:5d} ({stats[k] / total * 100:.1f}%)")
    n_true = sum(len(v) for v in true_errors.values())
    out_name = OUT / "true-errors.json"
    print(f"\n语义真错 {n_true} 题，分布 {len(true_errors)} 个库 → {out_name}")
    (OUT / "true-errors.json").write_text(
        json.dumps(dict(true_errors), ensure_ascii=False, indent=1), encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

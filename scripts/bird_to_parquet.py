"""BIRD dev 的 sqlite → parquet 导出，按语义契约的表清单出数。

用法：
  python scripts/bird_to_parquet.py --sqlite-dir var/bird/dev_databases --db financial

输入是 BIRD dev 官方发布解压出的 dev_databases 目录；输出到
fixtures/bird/<db>/，与 contracts/bird/<db>.yaml 配套提交。服务端用
AGENTDATUM_MANIFEST + AGENTDATUM_FIXTURES 指向这一对即可换数据集。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import duckdb


def main() -> int:
    parser = argparse.ArgumentParser(description="按契约把一个 BIRD sqlite 库导出为 parquet")
    parser.add_argument(
        "--sqlite-dir",
        type=Path,
        required=True,
        help="BIRD dev 解压出的 dev_databases 目录（含 <db>/<db>.sqlite）",
    )
    parser.add_argument("--db", default="financial", help="数据库名，与契约同名")
    parser.add_argument("--contract", type=Path, default=None, help="默认 contracts/bird/<db>.yaml")
    parser.add_argument("--out", type=Path, default=None, help="默认 fixtures/bird/<db>")
    args = parser.parse_args()

    from agentdatum.semantic.model import load_manifest

    contract = args.contract or ROOT / "contracts" / "bird" / f"{args.db}.yaml"
    out = args.out or ROOT / "fixtures" / "bird" / args.db
    sqlite_path = args.sqlite_dir / args.db / f"{args.db}.sqlite"
    if not contract.is_file():
        print(f"契约不存在：{contract}", file=sys.stderr)
        return 1
    if not sqlite_path.is_file():
        print(
            f"找不到 {sqlite_path}；请先从 https://bird-bench.github.io/ "
            "下载 BIRD dev 并解压出 dev_databases 目录",
            file=sys.stderr,
        )
        return 1

    tables = [model.table_reference for model in load_manifest(contract).models]

    con = duckdb.connect()
    con.execute("SET threads = 1")
    con.execute(f"ATTACH '{str(sqlite_path).replace(chr(39), chr(39) * 2)}' AS bird (READ_ONLY)")
    out.mkdir(parents=True, exist_ok=True)

    written: list[Path] = []
    missing: list[str] = []
    for table in tables:
        quoted = '"' + table.replace('"', '""') + '"'
        target = (out / f"{table}.parquet").resolve()
        try:
            con.execute(f"COPY bird.{quoted} TO '{target}' (FORMAT PARQUET)")
            written.append(target)
        except duckdb.Error:
            missing.append(table)
    if missing:
        print(f"契约要求、但 sqlite 中缺失的表：{missing}", file=sys.stderr)
        return 1
    for path in written:
        print(f"{path.name:44s} {path.stat().st_size / 1e6:8.1f} MB")
    print(f"完成：{len(written)} 张表 -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

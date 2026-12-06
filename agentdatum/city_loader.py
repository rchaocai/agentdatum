"""Client-side loader for the public city dimension table.

The protocol layer defines only the loader shape — peer rows in, one
status line out. This module is the host's adapter for one concrete
source: it creates a temporary table with columns declared here, and
inserts the peer's rows as bound parameters, so no external text can
become SQL.
"""

from __future__ import annotations

from collections.abc import Callable

import duckdb

from agentdatum.mcp import MCPCallResult

CITY_COLUMNS = ("city", "region", "region_code", "population_wan")


def make_city_loader(
    conn: duckdb.DuckDBPyConnection,
) -> Callable[[MCPCallResult], str]:
    """Turn structured peer rows into a temporary table we own.

    Fixture-side glue: it writes a temp table into the local DuckDB
    fixture, so it is a write sink on storage we own, not a query-engine
    door — outside the Connector protocol on purpose.

    The table's columns and types are declared here, not read from the
    peer's `columns` field; values travel as bound parameters, so no
    external text can become SQL. A malformed row is refused rather than
    coerced into a plausible-looking answer.
    """

    def load(result: MCPCallResult) -> str:
        structured = result.structured
        if structured is None:
            raise ValueError("外部工具没有返回结构化行，无法装载")
        rows = structured.get("rows")
        if not isinstance(rows, list) or not rows:
            raise ValueError("外部工具返回的行集为空或格式不符")
        conn.execute(
            "CREATE OR REPLACE TEMP TABLE city_profile "
            "(city VARCHAR, region VARCHAR, region_code VARCHAR, "
            "population_wan INTEGER)"
        )
        values: list[tuple[str, str, str, int]] = []
        for i, row in enumerate(rows):
            if not isinstance(row, (list, tuple)) or len(row) != 4:
                raise ValueError(f"第 {i + 1} 行不是四列维度记录")
            city, region, code = (str(row[j]) for j in range(3))
            population = row[3]
            if isinstance(population, bool) or not isinstance(population, int):
                raise ValueError(f"第 {i + 1} 行的人口字段不是整数")
            values.append((city, region, code, population))
        conn.executemany("INSERT INTO city_profile VALUES (?, ?, ?, ?)", values)
        return (
            f"已装载 {len(values)} 行外部维度数据到临时表 city_profile"
            f"（列：{'/'.join(CITY_COLUMNS)}）；外部文本未进入 SQL。"
        )

    return load

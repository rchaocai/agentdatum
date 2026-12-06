"""Southwind Mall data access owned by the MCP servers.

A server is a separate program. Reusing the client chapter's tool module
would drag the agent kernel into a process whose only job is to answer
three JSON-RPC methods, so the server keeps its own small read-only
reader. The two copies agree on the text they return, not on code
ownership — which is the point of a protocol boundary.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FIXTURES = ROOT / "fixtures" / "southwind"

ROW_CAP = 100
QUERY_TIMEOUT_S = 10.0

# Structural facts only, one block per table so get_schema(tables) can
# return a slice. Units and business calibers belong to the client.
TABLE_DOCS: dict[str, str] = {
    "customers": """customers(
  cust_id INTEGER 主键, name VARCHAR,
  city VARCHAR 可为 NULL（约 3%）,
  level VARCHAR 取值 bronze/silver/gold,
  created_at TIMESTAMP
)""",
    "orders": """orders(
  order_id INTEGER 主键, cust_id INTEGER → customers.cust_id,
  amt INTEGER, sts VARCHAR, pay_channel VARCHAR, created_at TIMESTAMP
)
  sts 实际取值（大小写混杂）: paid, Paid, PAID, refunded, PENDING, Cancelled
  pay_channel 实际取值（大小写混杂）: alipay, wxpay, Alipay, WXPAY, card""",
    "refunds": """refunds(
  refund_id INTEGER 主键, order_id INTEGER → orders.order_id,
  amt DECIMAL, reason VARCHAR, created_at TIMESTAMP
)""",
    "products": (
        "products(prod_id INTEGER 主键, name VARCHAR, cat VARCHAR, price DECIMAL)"
    ),
    "order_items": """order_items(
  item_id INTEGER 主键, order_id INTEGER → orders.order_id,
  prod_id INTEGER → products.prod_id, qty INTEGER, unit_price DECIMAL
)""",
    "events": (
        "events(cust_id INTEGER → customers.cust_id, event_type VARCHAR, ts TIMESTAMP)"
    ),
}

SCHEMA_TEXT = "\n".join(TABLE_DOCS.values())


class GuardError(Exception):
    pass


class QueryTimeoutError(Exception):
    pass


def connect(fixtures_dir: Path | None = None) -> duckdb.DuckDBPyConnection:
    fixtures = fixtures_dir or DEFAULT_FIXTURES
    conn = duckdb.connect(":memory:")
    # One thread keeps row order reproducible across runs of one query.
    conn.execute("SET threads = 1")
    for parquet in sorted(fixtures.glob("*.parquet")):
        conn.execute(
            f"CREATE TABLE {parquet.stem} AS SELECT * FROM read_parquet('{parquet}')"
        )
    return conn


def get_schema(tables: list[str] | None = None) -> str:
    if not tables:
        return SCHEMA_TEXT
    return "\n".join(TABLE_DOCS[t] for t in tables if t in TABLE_DOCS)


def assert_readonly(sql: str) -> None:
    """Coarse read-only gate: SELECT/WITH only, single statement."""
    if ";" in sql:
        raise GuardError("multiple statements are not allowed (found ';')")
    if not re.match(r"^\s*(select|with)\b", sql, flags=re.IGNORECASE):
        raise GuardError("only SELECT/WITH queries are allowed")


def run_sql(
    conn: duckdb.DuckDBPyConnection,
    sql: str,
    *,
    row_cap: int = ROW_CAP,
    timeout_s: float = QUERY_TIMEOUT_S,
) -> str:
    assert_readonly(sql)
    # One server process serves one request at a time, so no connection
    # lock is needed here; the watchdog still bounds a runaway query.
    timer = threading.Timer(timeout_s, conn.interrupt)
    timer.start()
    try:
        cursor = conn.execute(sql)
        rows = cursor.fetchmany(row_cap + 1)
    except duckdb.InterruptException as exc:
        raise QueryTimeoutError(f"查询在 {timeout_s}s 内未完成，已中断") from exc
    finally:
        timer.cancel()
    truncated = len(rows) > row_cap
    body = "\n".join(repr(row) for row in rows[:row_cap])
    note = f"\n(... truncated at {row_cap} rows)" if truncated else ""
    return f"{min(len(rows), row_cap)} row(s):\n{body}{note}"

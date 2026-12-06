"""Southwind Mall as an MCP server: the same two read tools the loop
already owns, reached through a protocol instead of a function call.

The server is a separate process with its own DuckDB connection. Nothing
about it is privileged from the client's point of view: its SQL tool is
exactly the kind of capability a permission gate should withhold by
default, and the demo does withhold it.
"""

from __future__ import annotations

import argparse

from mcp_servers.protocol import (
    CallResult,
    MCPServer,
    ToolDef,
    add_server_args,
    serve,
)
from mcp_servers.southwind_db import (
    ROW_CAP,
    assert_readonly,
    connect,
    get_schema,
    run_sql,
)

DEFAULT_PORT = 8765


def build(conn) -> MCPServer:
    def call_schema(args: dict) -> CallResult:
        return CallResult(get_schema(args.get("tables")))

    def call_sql(args: dict) -> CallResult:
        sql = args.get("sql", "")
        assert_readonly(sql)
        text = run_sql(
            conn,
            sql,
            row_cap=min(int(args.get("row_cap", ROW_CAP)), ROW_CAP),
        )
        return CallResult(text)

    defs = {
        "get_schema": (
            ToolDef(
                name="get_schema",
                description=(
                    "返回南风商城业务表结构：列名、类型、枚举列的实际取值。"
                    "tables 可选，省略返回全部。"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "tables": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "只要这些表的结构；省略则返回全部",
                        }
                    },
                    "required": [],
                },
            ),
            call_schema,
        ),
        "run_sql": (
            ToolDef(
                name="run_sql",
                description=(
                    "在南风商城数据库上执行一条只读查询（SELECT/WITH），"
                    f"最多返回 {ROW_CAP} 行。"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "sql": {
                            "type": "string",
                            "description": "单条 SELECT/WITH 查询",
                        },
                        "row_cap": {"type": "integer", "minimum": 1},
                    },
                    "required": ["sql"],
                },
            ),
            call_sql,
        ),
    }
    return MCPServer(
        "southwind",
        defs,
        instructions="只读数据服务：先查表结构，再写查询。金额列 orders.amt 以分存储。",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Southwind MCP server")
    add_server_args(parser)
    args = parser.parse_args()
    conn = connect()
    try:
        serve(build(conn), args, default_port=DEFAULT_PORT, module="southwind_mcp")
    finally:
        conn.close()


if __name__ == "__main__":
    main()

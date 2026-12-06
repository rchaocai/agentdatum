"""The single place where a target name becomes a live connector.

Adding an engine is three steps: declare its `DialectProfile` in the YAML,
implement `Connector`, and register its builder here. No caller above this
package names an engine — not the tool registry, not the compiler, not the
judge. ClickHouse and PostgreSQL have profiles or will get them, but no
builder yet: asking for one fails with `unregistered_connector` instead of
silently falling back to DuckDB. That refusal is the extension point.

`export_only` profiles are rendering destinations from ch19, not live
engines. The factory refuses them before a connection is ever touched.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agentdatum.connectors.base import (
    DEFAULT_TIMEOUT_S,
    Connector,
    ConnectorError,
)
from agentdatum.connectors.duckdb_conn import DuckDBConnector
from agentdatum.connectors.profiles import DialectProfile, load_profiles
from agentdatum.connectors.sqlite_conn import SQLiteConnector

if TYPE_CHECKING:
    import duckdb

Builder = Callable[..., Connector]

_BUILDERS: dict[str, Builder] = {}


def register_connector(name: str, builder: Builder) -> None:
    """Make one engine available to the whole runtime. Duplicate names are
    refused: an accidental re-registration would silently route queries to
    a different driver."""
    if name in _BUILDERS:
        raise ValueError(f"connector already registered: {name!r}")
    _BUILDERS[name] = builder


def available_connectors() -> tuple[str, ...]:
    """The engines that can actually execute SQL in this build."""
    return tuple(sorted(_BUILDERS))


def _build_duckdb(
    conn: duckdb.DuckDBPyConnection, profile: DialectProfile, **kw: Any
) -> Connector:
    return DuckDBConnector(
        conn,
        profile,
        guard=kw.get("guard"),
        timeout_s=kw.get("timeout_s", DEFAULT_TIMEOUT_S),
        interrupt=kw.get("interrupt"),
        owns=kw.get("owns", False),
    )


def _build_sqlite(
    conn: duckdb.DuckDBPyConnection | None, profile: DialectProfile, **kw: Any
) -> Connector:
    path = kw.get("sqlite_path")
    if conn is None:
        # Customer-engine mode: the file already exists, no fixture export.
        # This is how a deployment connects to an engine it does not own —
        # BIRD's evaluation being the first caller.
        if path is None:
            raise ConnectorError(
                "engine_error",
                "直连模式需要一个 SQLite 文件路径",
                "装配时传入 sqlite_path，或提供 DuckDB 连接走导出模式",
            )
        import sqlite3

        # Agent tool calls run in worker threads even when assembly ran
        # on the main thread. A cross-thread connection plus one lock
        # keeps the same connector usable from either side.
        return SQLiteConnector(
            sqlite3.connect(str(path), check_same_thread=False),
            profile,
            path=path,
            guard=kw.get("guard") or threading.Lock(),
        )
    if path is None:
        raise ConnectorError(
            "engine_error",
            "SQLite 连接器需要一个导出文件路径",
            "装配时传入 sqlite_path，或改用其他已注册引擎",
        )
    connector, _ = SQLiteConnector.from_fixture(
        conn, path, profile, guard=kw.get("guard") or threading.Lock()
    )
    return connector


register_connector("duckdb", _build_duckdb)
register_connector("sqlite", _build_sqlite)


def get_connector(
    name: str,
    conn: duckdb.DuckDBPyConnection | None = None,
    *,
    profiles_path: Path | None = None,
    guard: object = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    interrupt: Callable[[], None] | None = None,
    owns: bool = False,
    sqlite_path: Path | str | None = None,
) -> Connector:
    """Resolve one target name to one connector. This is the only way any
    caller obtains an execution object."""
    profiles = load_profiles(profiles_path)
    profile = profiles.get(name)
    if profile is None:
        raise ConnectorError(
            "unregistered_connector",
            f"未登记的连接器 {name!r}",
            f"从 {', '.join(sorted(profiles))} 中选择，或先补一份 DialectProfile",
        )
    if profile.export_only:
        raise ConnectorError(
            "export_only",
            f"{name} 只登记了文本出口，没有可执行连接器",
            "实现并实测一个 Connector，再用 register_connector() 注册",
        )
    builder = _BUILDERS.get(name)
    if builder is None:
        raise ConnectorError(
            "unregistered_connector",
            f"{name} 有 profile，但本构建没有注册它的连接器实现",
            "实现 Connector 并调用 register_connector()；本章不回退到默认引擎",
        )
    return builder(
        conn,
        profile,
        guard=guard,
        timeout_s=timeout_s,
        interrupt=interrupt,
        owns=owns,
        sqlite_path=sqlite_path,
    )


__all__ = ["available_connectors", "get_connector", "register_connector"]

"""The DuckDB connector: the primary execution exit.

The old ch25 `DuckDBBackend` is gone. Its three guards — one connection
lock spanning execute and fetch, an interrupt timer bounding the caller's
patience, and a driver-side `fetchmany(row_cap + 1)` — now live here, in
the only class allowed to open a cursor on the fixture connection. There
is no second place where a timeout or a row cap could be forgotten.

Ownership stays with the caller. `owns=False` is the default because the
fixture connection is shared with the compiler, the judge and the demo;
closing somebody else's connection would turn a capability check into a
lifecycle bug.
"""

from __future__ import annotations

import threading
from contextlib import nullcontext
from typing import TYPE_CHECKING

import duckdb

from agentdatum.connectors.base import (
    DEFAULT_TIMEOUT_S,
    ConnectorError,
    SQLResult,
    apply_limit,
)
from agentdatum.connectors.profiles import DialectProfile, translate

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping


class DuckDBConnector:
    """A `Connector` over the fixture connection. `prepare` is pure: it
    consults the profile and returns text, touching no connection."""

    def __init__(
        self,
        conn: duckdb.DuckDBPyConnection,
        profile: DialectProfile,
        *,
        guard: object = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        interrupt: Callable[[], None] | None = None,
        owns: bool = False,
    ) -> None:
        self._conn = conn
        self._owns = owns
        self._guard = guard
        self._timeout_s = timeout_s
        self._interrupt = interrupt or conn.interrupt
        self.name = profile.name
        self.dialect = profile.dialect
        self.profile = profile

    @property
    def type_map(self) -> Mapping[str, str]:
        return self.profile.type_map

    @property
    def quote_style(self) -> str:
        return self.profile.quote_style

    @property
    def limit_style(self) -> str:
        return self.profile.limit_style

    def prepare(self, sql: str, *, row_cap: int | None = None) -> str:
        rendered = translate(sql, self.profile)
        if row_cap is None:
            return rendered
        return apply_limit(rendered, row_cap, self.limit_style)

    def execute(
        self, sql: str, *, row_cap: int = 200, timeout_s: float | None = None
    ) -> SQLResult:
        """Run SQL already written in this connector's dialect. A caller
        holding canonical SQL calls `prepare()` first — the cross-engine
        harness does exactly that. Translation is not repeated here, so a
        renderer's type constructors and casts are never mistaken for
        unsupported functions. The driver-side `fetchmany` is the real
        cap: a SQL-level wrapper would break a CTE or a set operation."""
        statement = sql
        seconds = self._timeout_s if timeout_s is None else timeout_s
        lock = self._guard if self._guard is not None else nullcontext()
        with lock:
            timer = threading.Timer(seconds, self._interrupt)
            timer.start()
            try:
                cursor = self._conn.execute(statement)
                fetched = cursor.fetchmany(row_cap + 1)
                columns = tuple(str(part[0]) for part in (cursor.description or ()))
            except duckdb.InterruptException as exc:
                raise ConnectorError(
                    "timeout",
                    f"查询在 {seconds}s 内未完成，已中断",
                    "收窄扫描范围或调整超时，不要在超时后直接重试同一语句",
                ) from exc
            except duckdb.Error as exc:
                raise ConnectorError(
                    "engine_error",
                    f"后端执行失败：{exc}",
                    "检查目标 SQL 的方言与物理表名",
                ) from exc
            finally:
                timer.cancel()
        return SQLResult(
            tuple(tuple(row) for row in fetched[:row_cap]),
            columns,
            len(fetched) > row_cap,
        )

    def catalog(self) -> dict[str, dict[str, str]]:
        """One information_schema probe. The same connection lock spans
        it: assembly happens while other turns may hold the cursor."""
        lock = self._guard if self._guard is not None else nullcontext()
        with lock:
            rows = self._conn.execute(
                "SELECT table_name, column_name, data_type"
                " FROM information_schema.columns"
            ).fetchall()
        catalog: dict[str, dict[str, str]] = {}
        for table, column, data_type in rows:
            catalog.setdefault(str(table), {})[str(column)] = str(data_type)
        return catalog

    def row_counts(self, tables: tuple[str, ...]) -> dict[str, int]:
        """One count per named table, quoted: a catalog may legally hold a
        reserved word ("order" in BIRD's financial) and a bare FROM would
        not parse."""
        counts: dict[str, int] = {}
        lock = self._guard if self._guard is not None else nullcontext()
        with lock:
            for table in tables:
                quoted = '"' + table.replace('"', '""') + '"'
                counts[table] = int(
                    self._conn.execute(f"SELECT count(*) FROM {quoted}").fetchone()[0]
                )
        return counts

    def close(self) -> None:
        if self._owns:
            self._conn.close()


__all__ = ["DuckDBConnector"]

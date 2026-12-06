"""The second engine: a real SQLite file exported from the fixture.

ch19 copied DuckDB rows into an in-memory SQLite database with a coarse
three-way type map. That was enough to compare a handful of result sets,
but it was not a connector: it had no profile, no quoting rule, no
pagination spelling and no way to inspect the file it built. This module
keeps the same honest scope — same rows, different engine — and makes
every decision a declared field of `DialectProfile`.

The export is part of the connector, not of the compiler. `table_reference`
still resolves in `db.py` for the DuckDB fixture; here the DuckDB
connection is used once as a source of rows, then the SQLite file stands
on its own. A deployment would point the same `Connector` protocol at a
real database and skip the export entirely.

Types are mapped by family, never guessed. A DuckDB type outside the
contract's vocabulary is a refusal, because silently storing it as TEXT
would let a cross-engine comparison pass on a different meaning.
"""

from __future__ import annotations

import sqlite3
from contextlib import nullcontext
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agentdatum.connectors.base import (
    ConnectorError,
    SQLResult,
    apply_limit,
    quote_identifier,
)
from agentdatum.connectors.profiles import DialectProfile, translate
from agentdatum.semantic.model import TYPE_FAMILIES

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    import duckdb


def _family(kind: str) -> str | None:
    """DuckDB spells a family with parameters, e.g. DECIMAL(38, 9). The
    contract's vocabulary names families, so only the base spelling is
    looked up."""
    base = kind.lower().split("(", 1)[0].strip()
    for family, spellings in TYPE_FAMILIES.items():
        if base in spellings:
            return family
    return None


def _bindable(value: Any) -> Any:
    """sqlite3 adapts neither datetime nor Decimal. Converting here keeps
    the copied rows faithful as values without inventing a scalar type map
    for every engine the kernel might one day meet."""
    if isinstance(value, (datetime, date)):
        return value.isoformat(sep=" ")
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, bool):
        return int(value)
    return value


def discover_tables(conn: duckdb.DuckDBPyConnection) -> tuple[str, ...]:
    return tuple(str(row[0]) for row in conn.execute("SHOW TABLES").fetchall())


def export_tables(
    conn: duckdb.DuckDBPyConnection,
    destination: sqlite3.Connection,
    profile: DialectProfile,
    tables: Sequence[str] | None = None,
) -> dict[str, int]:
    """Create one SQLite table per source table and copy its rows.

    Source-side quoting is fixed by DuckDB; destination-side quoting comes
    from the profile. Mixing them would hide a quote-style mistake in the
    very layer whose job is to declare it.
    """
    names = tuple(tables) if tables is not None else discover_tables(conn)
    copied: dict[str, int] = {}
    for table in names:
        source_name = '"' + table.replace('"', '""') + '"'
        described = conn.execute(f"DESCRIBE {source_name}").fetchall()
        columns = [(str(row[0]), str(row[1])) for row in described]
        definitions: list[str] = []
        for name, kind in columns:
            family = _family(kind)
            if family is None:
                raise ConnectorError(
                    "unmapped_type",
                    f"物理表 {table!r} 的列 {name!r} 类型 {kind!r} 未登记",
                    "在契约类型词表中登记该类型族，并给出目标库映射",
                )
            definitions.append(
                f"{quote_identifier(name, profile.quote_style)} "
                f"{profile.type_map[family]}"
            )
        target_name = quote_identifier(table, profile.quote_style)
        destination.execute(f"CREATE TABLE {target_name} ({', '.join(definitions)})")
        rows = conn.execute(f"SELECT * FROM {source_name}").fetchall()
        placeholders = ", ".join("?" for _ in columns)
        destination.executemany(
            f"INSERT INTO {target_name} VALUES ({placeholders})",
            [tuple(_bindable(value) for value in row) for row in rows],
        )
        copied[table] = len(rows)
    destination.commit()
    return copied


class SQLiteConnector:
    """A `Connector` over an exported SQLite file. The file is left in
    place after `close()` so a run can be inspected afterwards."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        profile: DialectProfile,
        *,
        path: Path | str = ":memory:",
        exported: dict[str, int] | None = None,
        guard: object = None,
    ) -> None:
        self._conn = connection
        self._guard = guard
        self._path = Path(path)
        self.exported = dict(exported or {})
        self.name = profile.name
        self.dialect = profile.dialect
        self.profile = profile

    @classmethod
    def from_fixture(
        cls,
        conn: duckdb.DuckDBPyConnection,
        path: Path | str,
        profile: DialectProfile,
        *,
        tables: Sequence[str] | None = None,
        guard: object = None,
    ) -> tuple[SQLiteConnector, dict[str, int]]:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # The assembly thread opens the file, but every tool call runs in
        # an agent worker thread. SQLite connections are not thread-bound
        # when created this way; the guard below serialises their use.
        destination = sqlite3.connect(str(path), check_same_thread=False)
        copied = export_tables(conn, destination, profile, tables)
        return cls(
            destination, profile, path=path, exported=copied, guard=guard
        ), copied

    @property
    def path(self) -> Path:
        return self._path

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
        # SQL already rendered for this dialect. Canonical SQL must go
        # through `prepare()` at the caller; see crosscheck._execute().
        # sqlite3 has no interrupt path: `timeout_s` is ignored here, and
        # this is the documented fact the protocol docstring promises.
        statement = sql
        lock = self._guard if self._guard is not None else nullcontext()
        try:
            with lock:
                cursor = self._conn.execute(statement)
                fetched = cursor.fetchmany(row_cap + 1)
                columns = tuple(str(part[0]) for part in (cursor.description or ()))
        except sqlite3.Error as exc:
            # The engine's message names a missing function or column; the
            # statement itself is never echoed into a diagnostic.
            raise ConnectorError(
                "engine_error",
                f"SQLite 执行失败：{exc}",
                "检查目标 SQL 的函数与引用是否都在 profile 的能力表内",
            ) from exc
        return SQLResult(
            tuple(tuple(row) for row in fetched[:row_cap]),
            columns,
            len(fetched) > row_cap,
        )

    def catalog(self) -> dict[str, dict[str, str]]:
        """sqlite_master + PRAGMA table_info: the same physical truth the
        information_schema probe reports for DuckDB, from SQLite's own
        catalogs. Declared types carry SQLite's loose vocabulary (or
        nothing at all) — reported verbatim, never guessed."""
        catalog: dict[str, dict[str, str]] = {}
        lock = self._guard if self._guard is not None else nullcontext()
        with lock:
            names = [
                str(row[0])
                for row in self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                    " AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            ]
            for table in names:
                target = quote_identifier(table, self.quote_style)
                for row in self._conn.execute(f"PRAGMA table_info({target})"):
                    catalog.setdefault(table, {})[str(row[1])] = str(row[2] or "TEXT")
        return catalog

    def row_counts(self, tables: tuple[str, ...]) -> dict[str, int]:
        counts: dict[str, int] = {}
        lock = self._guard if self._guard is not None else nullcontext()
        with lock:
            for table in tables:
                target = quote_identifier(table, self.quote_style)
                counts[table] = int(
                    self._conn.execute(f"SELECT count(*) FROM {target}").fetchone()[0]
                )
        return counts

    def close(self) -> None:
        self._conn.close()


__all__ = ["SQLiteConnector", "discover_tables", "export_tables"]

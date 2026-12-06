"""A second engine for the generated statement.

A contract that only checks text can certify a statement its author never
ran. DuckDB is the default truth, but one engine agreeing with a string it
also generated is weak evidence; an independent SQLite execution of the
same caliber is a second opinion with a different type system and a
different function vocabulary.

This module is deliberately small: it copies the tables a case needs into
an in-memory SQLite database and runs the same statement there. It is not
a connector abstraction — ch27 owns that. It exists to make the claim
"the generated SQL is executable" mean something on this machine.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb


def _sqlite_type(duckdb_type: str) -> str:
    upper = duckdb_type.upper()
    if "INT" in upper:
        return "INTEGER"
    if any(word in upper for word in ("DOUBLE", "FLOAT", "DECIMAL", "REAL")):
        return "REAL"
    return "TEXT"


def _bindable(value: Any) -> Any:
    """sqlite3 does not adapt datetimes or Decimals by default. Converting
    here keeps the copy honest about values without inventing a type map
    for every DuckDB scalar."""
    if isinstance(value, (datetime, date)):
        return value.isoformat(sep=" ")
    if isinstance(value, Decimal):
        return float(value)
    return value


def build_sqlite(
    conn: duckdb.DuckDBPyConnection,
    tables: tuple[str, ...],
    *,
    path: Path | str = ":memory:",
) -> sqlite3.Connection:
    """Copy the named tables into SQLite. Types are coarse because the
    comparison that follows is on row multisets with a float tolerance,
    not on declared schema equivalence."""
    destination = sqlite3.connect(str(path))
    for table in tables:
        described = conn.execute(f'DESCRIBE "{table}"').fetchall()
        columns = [(str(row[0]), str(row[1])) for row in described]
        definitions = ", ".join(
            f'"{name}" {_sqlite_type(kind)}' for name, kind in columns
        )
        destination.execute(f'CREATE TABLE "{table}" ({definitions})')
        rows = conn.execute(f'SELECT * FROM "{table}"').fetchall()
        placeholders = ", ".join("?" for _ in columns)
        destination.executemany(
            f'INSERT INTO "{table}" VALUES ({placeholders})',
            [tuple(_bindable(value) for value in row) for row in rows],
        )
    destination.commit()
    return destination


def rows_of(connection: object, sql: str) -> tuple[tuple[object, ...], ...]:
    return tuple(
        tuple(row)
        for row in connection.execute(sql).fetchall()  # type: ignore[attr-defined]
    )


def same_multiset(
    left: tuple[tuple[object, ...], ...],
    right: tuple[tuple[object, ...], ...],
    *,
    tolerance: float = 1e-6,
) -> bool:
    """Rows are compared as a multiset with a float tolerance: neither
    engine promises a stable row order, and a DECIMAL/REAL difference is a
    representation change rather than a caliber change."""
    if len(left) != len(right):
        return False

    def key(row: tuple[object, ...]) -> tuple[object, ...]:
        return tuple(
            round(value, 6) if isinstance(value, float) else value for value in row
        )

    remaining = list(right)
    for row in left:
        wanted = key(row)
        for index, candidate in enumerate(remaining):
            if _close(wanted, key(candidate), tolerance):
                remaining.pop(index)
                break
        else:
            return False
    return not remaining


def _close(
    left: tuple[object, ...], right: tuple[object, ...], tolerance: float
) -> bool:
    for a, b in zip(left, right, strict=True):
        if isinstance(a, float) and isinstance(b, float):
            if abs(a - b) > tolerance:
                return False
        elif a != b:
            return False
    return True


__all__ = ["build_sqlite", "rows_of", "same_multiset"]

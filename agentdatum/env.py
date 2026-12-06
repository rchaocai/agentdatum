"""The execution environment: the container capabilities run in.

The regex gate in tools.assert_readonly is a convenience layer — fast
rejections, readable errors — and like every convenience layer it is
not a security boundary: a CTE-wrapped DELETE starts with WITH and
walks past it. This module is the boundary. The parquet fixtures are
materialized into a database file once, then reopened with
read_only=True: a write the regex lets through dies inside the engine,
with the engine's own refusal for a message.

Statement timeout and the row cap live one layer up (run_sql's
interrupt watchdog, the fetch limit) — DuckDB has no native statement
timeout, so the environment collects the knobs but the watchdog remains
the teaching-version implementation the earlier chapters shipped.
"""

from __future__ import annotations

import os
from pathlib import Path

import duckdb

DEFAULT_FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "southwind"
DB_FILENAME = "southwind.duckdb"


def resolved_fixtures(fixtures_dir: Path | None = None) -> Path:
    """Same override as agentdatum.db: explicit > AGENTDATUM_FIXTURES > default."""
    if fixtures_dir is not None:
        return fixtures_dir
    override = os.environ.get("AGENTDATUM_FIXTURES", "").strip()
    return Path(override) if override else DEFAULT_FIXTURES


class ExecutionEnvironment:
    """Context manager owning a connection the database itself keeps
    read-only.

    Materializing the file is a write, so it happens before the
    read-only open and the writer is closed first — an environment is
    either building the fixture or handing out read-only handles, never
    both. Enter twice from one process and both handles see the same
    file: DuckDB allows any number of read-only connections.
    """

    def __init__(
        self, fixtures_dir: Path | None = None, db_path: Path | None = None
    ) -> None:
        self._fixtures = resolved_fixtures(fixtures_dir)
        self._db_path = db_path or self._fixtures / DB_FILENAME
        self._conn: duckdb.DuckDBPyConnection | None = None

    @property
    def db_path(self) -> Path:
        return self._db_path

    def materialize(self) -> Path:
        """Build the database file from the parquet fixtures if missing
        or stale. Rebuilding is keyed on file mtimes: any newer parquet
        means the file is a projection, not a source of truth."""
        if self._db_path.exists() and not self._stale():
            return self._db_path
        conn = duckdb.connect(str(self._db_path))
        try:
            for table in conn.execute("SHOW TABLES").fetchall():
                conn.execute(f"DROP TABLE IF EXISTS {table[0]}")
            for parquet in sorted(self._fixtures.glob("*.parquet")):
                conn.execute(
                    f"CREATE TABLE {parquet.stem} AS"
                    f" SELECT * FROM read_parquet('{parquet}')"
                )
        finally:
            conn.close()
        return self._db_path

    def _stale(self) -> bool:
        db_mtime = self._db_path.stat().st_mtime
        return any(
            p.stat().st_mtime > db_mtime for p in self._fixtures.glob("*.parquet")
        )

    def __enter__(self) -> ExecutionEnvironment:
        self.materialize()
        self._conn = duckdb.connect(str(self._db_path), read_only=True)
        # One thread, for the same byte-reproducibility reason as db.py.
        self._conn.execute("SET threads = 1")
        return self

    def __exit__(self, *_) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    @property
    def connection(self) -> duckdb.DuckDBPyConnection:
        if self._conn is None:
            raise RuntimeError("environment is not open — use it as a context manager")
        return self._conn

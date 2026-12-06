"""Physical data access for the DuckDB backend, and only for that backend.

The compile frontend never sees a path. catalog.py derives the schemas
DataFusion binds against from the contract models themselves, so a
deployment whose rows live behind a connector — with no local file at
all — can use the same compiler unchanged. Here, and only here, a
contract model's `table_reference` is resolved to a local parquet file
for this chapter's fixture backend. ch27 no longer exposes a backend
class: every execution object comes from the connector factory,
and this module only builds the lazy views that connection reads.

`connect_for_contract()` asks the contract which physical tables exist;
`connect()` without that argument falls back to discovering the fixture
directory, which older chapter scripts still rely on. Both register
lazy `read_parquet` views, not materialised tables: a query reads only
the row groups it needs. ch08's `ExecutionEnvironment.materialize()`
still builds its own database file for the read-only gate; that is a
separate path with its own lifecycle.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path

import duckdb

DEFAULT_FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "southwind"


def resolved_fixtures(fixtures_dir: Path | None = None) -> Path:
    """Fixture root: explicit argument > AGENTDATUM_FIXTURES env > chapter default.

    A deployment can point the same compiler and the same tools at another
    contract's parquet files without copying them into this repository.
    """
    if fixtures_dir is not None:
        return fixtures_dir
    override = os.environ.get("AGENTDATUM_FIXTURES", "").strip()
    return Path(override) if override else DEFAULT_FIXTURES


def parquet_path(table_reference: str, fixtures_dir: Path | None = None) -> Path:
    """Where this fixture backend keeps one physical table's rows.

    A contract model names a logical object; the same name is the parquet
    stem here. This is a property of the local fixture connector, not of
    the semantic layer — no compiler code calls it.
    """
    root = resolved_fixtures(fixtures_dir)
    return root / f"{table_reference}.parquet"


def connect(
    fixtures_dir: Path | None = None,
    *,
    table_references: Sequence[str] | None = None,
) -> duckdb.DuckDBPyConnection:
    """Open the backend with one lazy view per declared physical table."""
    fixtures = resolved_fixtures(fixtures_dir)
    if table_references is None:
        names = [parquet.stem for parquet in sorted(fixtures.glob("*.parquet"))]
    else:
        names = list(dict.fromkeys(table_references))
    conn = duckdb.connect(":memory:")
    # One thread: parallel hash aggregation returns unordered rows in a
    # different order per execution, and the tool_result payload would
    # differ between two runs of the same query. Row order is not a SQL
    # fact — the judge has compared multisets since ch03 — but the log's
    # bytes are, and pinning the thread count keeps them reproducible.
    conn.execute("SET threads = 1")
    for name in names:
        path = parquet_path(name, fixtures)
        if not path.is_file():
            raise FileNotFoundError(
                f"fixture backend: {name!r} has no parquet file at {path}"
            )
        quoted = '"' + name.replace('"', '""') + '"'
        escaped = str(path).replace("'", "''")
        conn.execute(f"CREATE VIEW {quoted} AS SELECT * FROM read_parquet('{escaped}')")
    return conn


def connect_for_contract(
    manifest_path: Path, fixtures_dir: Path | None = None
) -> duckdb.DuckDBPyConnection:
    """Assemble the backend from the contract's declared table list.

    `load_manifest()` only parses YAML; it needs no connection. Reading
    the contract before the backend exists keeps the dependency pointing
    one way: contract -> physical access, never the reverse.
    """
    from agentdatum.semantic.model import load_manifest

    manifest = load_manifest(manifest_path)
    return connect(
        fixtures_dir,
        table_references=[model.table_reference for model in manifest.models],
    )


__all__ = [
    "DEFAULT_FIXTURES",
    "connect",
    "connect_for_contract",
    "parquet_path",
]

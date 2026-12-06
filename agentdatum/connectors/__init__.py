"""The connector edge for ch27: the one execution exit.

Everything that knows a target database lives here. `get_connector()` is
the single entry point: the tool registry, both execution lanes, the
cross-engine judge and the demo all ask the factory for a `Connector`.
No caller opens a cursor on its own, and no caller names an engine except
as a configuration value.

`ConnectorSet` is the assembly point for the two-engine verification run.
Adding ClickHouse or PostgreSQL means adding a profile, implementing
`Connector`, and calling `register_connector()` once — nothing above this
package changes.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

from agentdatum.connectors.base import (
    CAPABILITIES,
    Connector,
    ConnectorError,
    apply_limit,
    quote_identifier,
)
from agentdatum.connectors.crosscheck import (
    CrossCase,
    matches_expectations,
    read_cases,
    run_cross_engine,
)
from agentdatum.connectors.duckdb_conn import DuckDBConnector
from agentdatum.connectors.factory import (
    available_connectors,
    get_connector,
    register_connector,
)
from agentdatum.connectors.profiles import (
    DialectProfile,
    FunctionRule,
    capability_matrix,
    load_profiles,
    translate,
    with_rule,
)
from agentdatum.connectors.sqlite_conn import SQLiteConnector

if TYPE_CHECKING:
    import duckdb


@dataclass
class ConnectorSet:
    primary: Connector
    secondary: Connector
    profiles: MappingProxyType[str, DialectProfile]
    exported: dict[str, int]

    def close(self) -> None:
        self.secondary.close()


def assemble_connectors(
    conn: duckdb.DuckDBPyConnection,
    sqlite_path: Path | str,
    *,
    profiles_path: Path | None = None,
) -> ConnectorSet:
    """One call from the fixture connection to two engines, both obtained
    through the same factory."""
    profiles = load_profiles(profiles_path)
    primary = get_connector("duckdb", conn, profiles_path=profiles_path)
    secondary = get_connector(
        "sqlite", conn, profiles_path=profiles_path, sqlite_path=sqlite_path
    )
    exported = dict(getattr(secondary, "exported", {}))
    return ConnectorSet(primary, secondary, profiles, exported)


__all__ = [
    "CAPABILITIES",
    "Connector",
    "ConnectorError",
    "ConnectorSet",
    "CrossCase",
    "DialectProfile",
    "DuckDBConnector",
    "FunctionRule",
    "SQLiteConnector",
    "apply_limit",
    "assemble_connectors",
    "available_connectors",
    "capability_matrix",
    "get_connector",
    "load_profiles",
    "matches_expectations",
    "quote_identifier",
    "read_cases",
    "register_connector",
    "run_cross_engine",
    "translate",
    "with_rule",
]

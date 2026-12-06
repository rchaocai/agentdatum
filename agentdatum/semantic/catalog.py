"""The compile-time catalog, generated from the contract alone.

A binder needs column names and families, not rows. This module turns
each contract model into an empty in-memory table: `CREATE TABLE` over
the manifest's physical columns, with no file-backed registration, no
path and no data provider. The compiler therefore never opens a source —
in a real deployment the data may live behind a connector that has no
file path at all. Physical access belongs to the SQL backend (db.py),
which is the only component that knows where rows come from.

Calculated columns are contract-side: they exist as expressions in the
policy-derived views, not as stored fields, so registering them would
invent storage the contract never declared. An unknown type family is a
hard refusal at assembly time rather than a guessed SQL spelling.

`scan_tables` is the other product of this loop. The bound plan names a
registered shell (`__physical_orders`), and the export layer maps that
name back to the contract's `table_reference`. It is a declaration read
from the manifest, not a capture of engine-assigned ids. It describes
storage, not permission: hr_salary is in it even though no default
subject may name it, because visibility was settled by check_references
before any plan existed.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING

from datafusion import SessionContext

from agentdatum.semantic.dfview import physical_name
from agentdatum.semantic.model import TYPE_FAMILIES, SemanticModel

if TYPE_CHECKING:
    from agentdatum.semantic.model import Manifest

# Families, not engine spellings: the binder only uses these to type a
# column reference. No arithmetic is performed on the compile frontend,
# so a family carries exactly as much information as binding needs. A
# type outside the contract's vocabulary is refused, never coerced.
#
# date/timestamp map to VARCHAR rather than the engine's native date type.
# These shells exist for binding and policy checks only — no rows, no
# execution happens here. The execution backends store ISO date strings as
# text (SQLite has no date type), and the SQL the model writes legitimately
# applies string functions such as substr(dob, 1, 4). Declaring a native
# DATE here makes DataFusion reject those calls even though the statement
# is valid for the backend that will run it. VARCHAR binds the same
# comparisons, ordering and MIN/MAX correctly for ISO-8601 text and keeps
# every backend on one consistent contract type. This is a property of the
# contract family, not a per-model or per-question special case.
_SQL_TYPES = MappingProxyType(
    {
        "integer": "BIGINT",
        "decimal": "DECIMAL(38, 9)",
        "float": "DOUBLE",
        "varchar": "VARCHAR",
        "timestamp": "VARCHAR",
        "date": "VARCHAR",
        "boolean": "BOOLEAN",
    }
)


class CatalogContractError(ValueError):
    """The contract cannot produce a compile-time catalog."""


def _family(type_name: str) -> str:
    for family, spellings in TYPE_FAMILIES.items():
        if type_name in spellings:
            return family
    raise CatalogContractError(
        f"unknown contract type family {type_name!r}; known: {'/'.join(TYPE_FAMILIES)}"
    )


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def contract_ddl(model: SemanticModel) -> str:
    """One empty table declaration, derived only from the contract model."""
    columns = [
        f"{_quote(column.name)} {_SQL_TYPES[_family(column.type)]}"
        for column in model.columns
        if column.expression is None
    ]
    if not columns:
        raise CatalogContractError(
            f"model {model.name!r} declares no physical column to bind against"
        )
    joined = ", ".join(columns)
    return f"CREATE TABLE {_quote(physical_name(model.name))} ({joined})"


def register_contract_catalog(
    context: SessionContext, manifest: Manifest
) -> dict[str, str]:
    """Register every contract model as a zero-row shell.

    The DDL runs at assembly time with the context's default options.
    Queries still go through `sql_with_options()` with DDL/DML closed,
    so a model-written statement cannot create a table of its own.
    """
    scan_tables: dict[str, str] = {}
    for model in manifest.models:
        context.sql(contract_ddl(model))
        scan_tables[physical_name(model.name)] = model.table_reference
    return scan_tables


__all__ = [
    "CatalogContractError",
    "contract_ddl",
    "register_contract_catalog",
]

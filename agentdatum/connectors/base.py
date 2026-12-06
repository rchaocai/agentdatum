"""The one execution contract. Everything that runs SQL is a `Connector`.

There is no second execution exit in this chapter. The tool registry, both
execution lanes, the cross-engine judge and the demo all obtain a connector
from `connectors/factory.py` and call `execute()`. The old `SQLBackend` /
`DuckDBBackend` pair has been deleted: its connection lock, interrupt timer
and driver-side `fetchmany` now live inside `DuckDBConnector`, so a timeout
or a row cap cannot be forgotten in a second implementation.

`SQLResult` is the one value type crossing the edge: plain Python rows,
columns and a truncation flag. No Arrow table, DataFrame or driver object
escapes, so the truth judge (ch03) and the answer boundary (ch23) need no
second reader.

A connector owns the target dialect, the type vocabulary, the quoting and
pagination style, and the list of functions the target can actually
execute. `prepare` is a pure text step that translates canonical SQL into
the target dialect and applies the capability gates; `execute` runs SQL
already written in that dialect and is the only method that opens a
cursor. Keeping them apart is what makes a capability refusal observable
— a function the target cannot run is refused while preparing, not
discovered later as an opaque engine error — and it keeps a renderer's
type constructors out of the function vocabulary.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from collections.abc import Mapping

    from agentdatum.connectors.profiles import DialectProfile

DEFAULT_TIMEOUT_S = 30.0

CapabilityState = Literal["supported", "refused", "degraded", "unverified"]

# The matrix is a declaration, not a discovery. A capability absent from
# this vocabulary is a typo in a profile, which assembly must refuse rather
# than print as a blank cell.
CAPABILITIES: tuple[str, ...] = (
    "execute",
    "canonical_transpile",
    "function_lower",
    "function_strftime",
    "function_date_trunc",
    "decimal_exact",
    "timestamp_type",
    "window_function",
    "cte",
)

REFUSAL_KINDS: frozenset[str] = frozenset(
    {
        "unsupported_function",
        "unmapped_function",
        "target_function_unavailable",
        "unsupported_quote_style",
        "unsupported_limit_style",
        "unmapped_type",
        "export_only",
        "unregistered_connector",
        "timeout",
        "engine_error",
    }
)

QUOTE_STYLES: tuple[str, ...] = ("double_quote", "backtick")
LIMIT_STYLES: tuple[str, ...] = ("limit", "fetch_first")


@dataclass(frozen=True)
class SQLResult:
    """Rows as values, with the columns and the truncation flag the
    caller needs to build one RowBatch. `truncated` is a fact about the
    result set, not an estimate."""

    rows: tuple[tuple[object, ...], ...]
    columns: tuple[str, ...]
    truncated: bool


class ConnectorError(Exception):
    """A classified edge-side failure. Callers branch on `kind`; the
    message is for a human reader and never carries the offending SQL."""

    def __init__(self, kind: str, message: str, hint: str) -> None:
        super().__init__(message)
        if kind not in REFUSAL_KINDS:
            raise ValueError(f"unregistered connector error kind: {kind!r}")
        self.kind = kind
        self.message = message
        self.hint = hint

    def render(self) -> str:
        return f"[{self.kind}] {self.message} | 修法：{self.hint}"


def quote_identifier(name: str, style: str) -> str:
    """One identifier in the target's quoting style. Export and DDL use
    this instead of interpolating a raw name, so a contract column can
    never become a SQL fragment on the way into a second engine."""
    if style == "double_quote":
        return '"' + name.replace('"', '""') + '"'
    if style == "backtick":
        return "`" + name.replace("`", "``") + "`"
    raise ConnectorError(
        "unsupported_quote_style",
        f"目标库未登记引用风格 {style!r}",
        f"从 {', '.join(QUOTE_STYLES)} 中选择，或先登记该风格的实现",
    )


def apply_limit(sql: str, row_cap: int, style: str) -> str:
    """The pagination spelling. The driver still fetches at most
    `row_cap + 1` rows; these two limits are not redundant, because a
    dialect whose wrapper is wrong must not silently return everything."""
    if row_cap < 1:
        raise ValueError("row_cap must be positive")
    if style == "limit":
        return f"SELECT * FROM ({sql}) AS __limited LIMIT {row_cap + 1}"
    if style == "fetch_first":
        return f"{sql} OFFSET 0 ROWS FETCH FIRST {row_cap + 1} ROWS ONLY"
    raise ConnectorError(
        "unsupported_limit_style",
        f"目标库未登记分页风格 {style!r}",
        f"从 {', '.join(LIMIT_STYLES)} 中选择，或先登记该风格的实现",
    )


class Connector(Protocol):
    """What every execution caller needs from a data source. `type_map`,
    `quote_style` and `limit_style` are views of the same `DialectProfile`,
    exposed on the protocol so a caller can inspect the edge without
    importing the profile loader."""

    name: str
    dialect: str
    profile: DialectProfile

    @property
    def type_map(self) -> Mapping[str, str]: ...

    @property
    def quote_style(self) -> str: ...

    @property
    def limit_style(self) -> str: ...

    def prepare(self, sql: str, *, row_cap: int | None = None) -> str: ...

    def execute(
        self, sql: str, *, row_cap: int = 200, timeout_s: float | None = None
    ) -> SQLResult:
        """Run SQL already written in this connector's dialect. A per-call
        `timeout_s` overrides the instance default where the engine can be
        interrupted; an engine without an interrupt path ignores it and
        documents that fact."""

    def catalog(self) -> dict[str, dict[str, str]]:
        """The live physical truth: table → column → the engine's own type
        string. The contract declares what should be there; this reports
        what actually is — the input to contract validation and to the
        dry-plan reference check's fallback names."""

    def row_counts(self, tables: tuple[str, ...]) -> dict[str, int]:
        """One count per named table, taken now. Assembly-time callers
        (the dry-plan cost snapshot) consume this; a stale snapshot is
        possible by design, which is why cost stays advisory."""

    def close(self) -> None: ...


__all__ = [
    "CAPABILITIES",
    "DEFAULT_TIMEOUT_S",
    "LIMIT_STYLES",
    "QUOTE_STYLES",
    "REFUSAL_KINDS",
    "CapabilityState",
    "Connector",
    "ConnectorError",
    "SQLResult",
    "apply_limit",
    "quote_identifier",
]

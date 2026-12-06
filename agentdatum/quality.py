"""Data-quality probes as ordinary tools.

The compiler answers questions about meaning; a quality probe answers
questions about the physical rows behind that meaning. Both belong on the
same tool face and pass the same five-stage contract pipeline, but a
probe is not a special case in the loop: it is one ToolSpec, one read-only
statement, and one row set the ch03 judge can compare against a golden.

Model and column names arrive from the model, so both are resolved
against the manifest before any text reaches SQL. An undeclared model
cannot be named and an undeclared column cannot be probed — the same
whitelist ch22 applies to compiled references, applied once more at this
door. Quoting goes through ch27's quote_identifier; a declared name
containing a quote stays one identifier instead of becoming a fragment.

These probes deliberately live outside tools.py. Registering them in the
default face would change every earlier chapter's system prompt, since
system_prompt() renders the registry's tool list. A profile opts into a
probe by naming it, and the tool description therefore enters exactly
that profile's prompt.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

from agentdatum.connectors.base import quote_identifier
from agentdatum.grounding import GroundingLedger, ResultSheet
from agentdatum.messages import ToolSpec
from agentdatum.semantic.model import Manifest

QualityKind = Literal["null_rate", "enum_drift", "primary_key_uniqueness"]

QUALITY_KINDS: tuple[QualityKind, ...] = (
    "null_rate",
    "enum_drift",
    "primary_key_uniqueness",
)

QUOTE_STYLE = "double_quote"

# Every statement is a single read-only SELECT over one physical table.
# {table} and {column} are quoted identifiers derived from the contract,
# never from free text; the cast keeps enum_drift meaningful for non-text
# columns without letting the caller choose a function.
STATEMENTS: dict[QualityKind, str] = {
    "null_rate": (
        "SELECT COUNT(*) AS total, "
        "COUNT(*) FILTER (WHERE {column} IS NULL) AS nulls, "
        "CASE WHEN COUNT(*) = 0 THEN NULL ELSE "
        "CAST(COUNT(*) FILTER (WHERE {column} IS NULL) AS DOUBLE) / COUNT(*) "
        "END AS rate FROM {table}"
    ),
    "enum_drift": (
        "SELECT COUNT(DISTINCT {column}) AS observed, "
        "COUNT(DISTINCT lower(CAST({column} AS VARCHAR))) AS folded, "
        "COUNT(DISTINCT {column}) - "
        "COUNT(DISTINCT lower(CAST({column} AS VARCHAR))) AS drift "
        "FROM {table}"
    ),
    "primary_key_uniqueness": (
        "SELECT COUNT(*) AS total, "
        "COUNT(DISTINCT {column}) AS distinct_values, "
        "COUNT(*) - COUNT(DISTINCT {column}) AS duplicates FROM {table}"
    ),
}

DESCRIPTIONS: dict[QualityKind, str] = {
    "null_rate": "统计某列的空值率，返回总行数、空值行数与比率",
    "enum_drift": "统计枚举列的大小写漂移，返回原值数、折叠值数与差值",
    "primary_key_uniqueness": "检查主键列唯一性，返回总行数、不同值数与重复行数",
}


class QualityError(ValueError):
    """A shape the probe refuses before it reaches SQL.

    Callers branch on `kind`; `message` names the address that failed and
    `hint` says how to correct it. No statement is echoed, so a rejected
    attempt cannot be used to discover physical table names.
    """

    def __init__(self, kind: str, message: str, hint: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.hint = hint

    def render(self) -> str:
        return f"[{self.kind}] {self.message} | 修法：{self.hint}"


@dataclass(frozen=True)
class QualityReport:
    """One probe's result set, with the statement that produced it.

    `rows` is the truth a judge compares; `render()` is only the wire
    text the model sees. Keeping them on one object stops the two from
    describing different executions.
    """

    kind: QualityKind
    model: str
    column: str
    columns: tuple[str, ...]
    rows: tuple[tuple[object, ...], ...]
    statement: str

    def render(self) -> str:
        body = "; ".join(repr(row) for row in self.rows)
        return (
            f"[{self.kind}] {self.model}.{self.column} "
            f"columns={','.join(self.columns)} rows={body}\n"
            f"SQL: {self.statement}"
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "model": self.model,
            "column": self.column,
            "columns": list(self.columns),
            "rows": [list(row) for row in self.rows],
            "statement": self.statement,
        }


def _address(manifest: Manifest, model_name: str, column_name: str) -> tuple[str, str]:
    """Resolve two untrusted names to quoted physical identifiers."""
    model = manifest.model(model_name)
    if model is None:
        raise QualityError(
            "unknown_model",
            f"契约里没有模型 {model_name!r}",
            "先用契约里已声明的模型名，或在装配期把该模型收进当前 Profile 的可见子集",
        )
    column = model.column(column_name)
    if column is None:
        raise QualityError(
            "unknown_column",
            f"模型 {model_name} 没有声明列 {column_name!r}",
            "改用该模型已声明的列名；计算列只在契约侧存在",
        )
    if column.expression is not None:
        raise QualityError(
            "derived_column",
            f"{model_name}.{column_name} 是计算列，物理表里没有这一列",
            "对表达式引用的物理列做质量检查，不要对派生列做",
        )
    return (
        quote_identifier(model.table_reference, QUOTE_STYLE),
        quote_identifier(column_name, QUOTE_STYLE),
    )


def check(
    kind: QualityKind,
    model_name: str,
    column_name: str,
    *,
    connector: object,
    manifest: Manifest,
) -> QualityReport:
    """Run one probe and return its row set.

    The statement is assembled only from quoted, contract-declared
    identifiers. There is no user-supplied SQL on this path, so the
    read-only guard used by the compiled lanes has nothing left to check.
    """
    if kind not in STATEMENTS:
        raise QualityError(
            "unknown_kind",
            f"未登记的质量检查种类 {kind!r}",
            f"从 {', '.join(QUALITY_KINDS)} 中选择",
        )
    table, column = _address(manifest, model_name, column_name)
    statement = STATEMENTS[kind].format(table=table, column=column)
    result = connector.execute(statement)
    return QualityReport(
        kind, model_name, column_name, result.columns, result.rows, statement
    )


def make_quality_tool(
    kind: QualityKind,
    connector: object,
    manifest: Manifest,
    ledger: GroundingLedger | None = None,
) -> tuple[ToolSpec, Callable[..., str]]:
    """One spec and one bound handler, ready for ToolRegistry.register.

    A probe's rows are a result set like any other: when a ledger is
    supplied they are recorded with numbered claim slots, so a quality
    conclusion can cite its measured numbers and pass the same answer
    boundary as an intent or semantic-SQL query. Without a ledger the
    handler still works, but its numbers carry no citable slot.
    """
    spec = ToolSpec(
        name=kind,
        description=DESCRIPTIONS[kind],
        input_schema={
            "type": "object",
            "properties": {
                "model": {"type": "string", "description": "契约里已声明的模型名"},
                "column": {"type": "string", "description": "该模型已声明的物理列名"},
            },
            "required": ["model", "column"],
        },
    )

    def call(model: str, column: str) -> str:
        report = check(kind, model, column, connector=connector, manifest=manifest)
        rendered = report.render()
        if ledger is None:
            return rendered
        sheet = ResultSheet.from_rows(
            report.statement,
            report.rows,
            report.columns,
            slot_offset=ledger.next_offset(),
        )
        ledger.record(sheet)
        if ledger.claim_slots_enabled:
            return rendered + "\n" + sheet.render_claims()
        return rendered

    return spec, call


def register_quality_tools(
    registry: object,
    connector: object,
    manifest: Manifest,
    names: Sequence[str],
    ledger: GroundingLedger | None = None,
) -> tuple[str, ...]:
    """Register the named probes on a registry the caller owns.

    `names` comes from the profile's tool list, not from a scan of this
    module. A profile that names no probe gets none, and a misspelled
    name dies in load_profiles before a registry is built. Passing the
    session ledger makes each probe's rows citable by the answer boundary.
    """
    registered: list[str] = []
    for name in names:
        if name not in QUALITY_KINDS:
            continue
        spec, handler = make_quality_tool(  # type: ignore[arg-type]
            name, connector, manifest, ledger
        )
        registry.register(spec, handler)  # type: ignore[attr-defined]
        registered.append(name)
    return tuple(registered)


QUALITY_SPECS = MappingProxyType({kind: DESCRIPTIONS[kind] for kind in QUALITY_KINDS})

__all__ = [
    "DESCRIPTIONS",
    "QUALITY_KINDS",
    "QUALITY_SPECS",
    "STATEMENTS",
    "QualityError",
    "QualityKind",
    "QualityReport",
    "check",
    "make_quality_tool",
    "register_quality_tools",
]

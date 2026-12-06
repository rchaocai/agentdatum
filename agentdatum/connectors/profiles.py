"""Dialect profiles: the explicit capability table of the edge.

ch19 left a documented gap. `transpile()` converts canonical SQL into a
target dialect and states that executability is somebody else's problem;
its own boundary section records a `DATE_TRUNC` that sqlglot renders as
`TIMESTAMP_TRUNC(created_at, MONTH)` — parseable, contract-clean, and
unrunnable on SQLite. A text conversion cannot know what the target can
execute, because it has no capability table to consult.

This module adds that table. Each `DialectProfile` is reviewable data: a
type vocabulary, a quoting and pagination style, a per-function decision
and the concrete set of functions the target is known to run. Two gates
enforce it. The first classifies every function of the canonical tree;
the second re-parses the rendered text and checks it against the target's
executable vocabulary. The second gate is not belt-and-braces decoration:
a dialect writer can emit a function the source never named, and without
it a `passthrough` rule would let that function through.

The rule for a gap is refuse-with-diagnosis, not guess. Steps that cannot
be expressed faithfully on the target are reported by name and stopped;
nothing is silently downgraded into a statement that runs and computes
something else.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

import sqlglot
import yaml
from sqlglot import exp
from sqlglot.errors import ParseError

from agentdatum.connectors.base import (
    CAPABILITIES,
    LIMIT_STYLES,
    QUOTE_STYLES,
    CapabilityState,
    ConnectorError,
)
from agentdatum.semantic.model import TYPE_FAMILIES
from agentdatum.semantic.sql import DEFAULT_DIALECT

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PROFILES = ROOT / "fixtures" / "semantic" / "ch27.profiles.yaml"

Strategy = Literal["passthrough", "rewrite", "refuse"]
STRATEGIES: tuple[Strategy, ...] = ("passthrough", "rewrite", "refuse")

# sqlglot names a node after the spelling it parsed, not after the
# contract's function vocabulary: DuckDB's DATE_TRUNC arrives as
# TimestampTrunc, and STRFTIME as TimeToStr. Normalising here keeps the
# profile's keys in the language a contract author actually writes.
_AST_FUNCTION_NAMES = MappingProxyType(
    {
        "timestamp_trunc": "date_trunc",
        "date_trunc": "date_trunc",
        "time_to_str": "strftime",
        "str_to_time": "strptime",
    }
)

# These are shape nodes of the expression tree, not callable capabilities
# of a database. A CAST introduced by a dialect writer is a type
# conversion, not a function the target has to support by name.
_STRUCTURAL_FUNCS: tuple[type[exp.Func], ...] = (exp.Case, exp.If, exp.Cast)

# The second gate reads spellings, not AST classes. Re-parsing the
# rendered text with sqlglot introduces nodes of its own (SQLite's
# STRFTIME comes back as both TimeToStr and TsOrDsToTimestamp), so the
# question "which function names will the engine actually see?" is
# answered more faithfully from the text than from the parser's model of
# it.
_FUNCTION_CALL = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_NON_FUNCTION_KEYWORDS = frozenset(
    {
        "as",
        "and",
        "or",
        "not",
        "in",
        "on",
        "by",
        "over",
        "case",
        "when",
        "then",
        "else",
        "end",
        "cast",
        "try_cast",
        "select",
        "from",
        "where",
        "group",
        "order",
        "having",
        "limit",
        "offset",
        "filter",
        "within",
        "partition",
        "distinct",
        "exists",
        "values",
        "interval",
        "null",
    }
)

_PROFILE_KEYS = frozenset(
    {
        "name",
        "dialect",
        "quote_style",
        "limit_style",
        "type_map",
        "executable_functions",
        "function_map",
        "export_only",
        "note",
    }
)
_RULE_KEYS = frozenset({"strategy", "target", "note", "hint"})


class ProfileError(ValueError):
    """A profile file that cannot be assembled into a capability table."""


def _reject_unknown(
    record: dict[str, Any], allowed: frozenset[str], where: str
) -> None:
    unknown = set(record) - allowed
    if unknown:
        raise ProfileError(f"{where}: unknown keys {sorted(unknown)}")


@dataclass(frozen=True)
class FunctionRule:
    """One function's decision on one target. `refuse` must carry a hint;
    `rewrite` must name the spelling it rewrites to. Both are checked at
    load time so a half-written rule cannot turn into a silent downgrade."""

    source: str
    strategy: Strategy
    target: str = ""
    note: str = ""
    hint: str = ""

    def __post_init__(self) -> None:
        if self.strategy not in STRATEGIES:
            raise ProfileError(f"{self.source}: unknown strategy {self.strategy!r}")
        if self.strategy == "refuse" and not self.hint:
            raise ProfileError(f"{self.source}: a refusal needs a hint")
        if self.strategy == "rewrite" and not self.target:
            raise ProfileError(f"{self.source}: a rewrite needs a target spelling")

    @property
    def executable(self) -> bool:
        return self.strategy != "refuse"


@dataclass(frozen=True)
class DialectProfile:
    """The whole edge contract for one target. `export_only` marks a
    dialect that is a rendering target but has no live connection here;
    recording that explicitly is what keeps a text export from being
    mistaken for a second executable engine."""

    name: str
    dialect: str
    quote_style: str
    limit_style: str
    type_map: MappingProxyType[str, str]
    executable_functions: frozenset[str]
    function_map: MappingProxyType[str, FunctionRule]
    export_only: bool = False
    note: str = ""

    def rule(self, function: str) -> FunctionRule | None:
        return self.function_map.get(function)

    def capabilities(self) -> dict[str, CapabilityState]:
        """Capability states are derived from the profile, not stored in a
        second table. A matrix that disagreed with the type or function
        data would be worse than no matrix at all."""
        states: dict[str, CapabilityState] = {}
        for capability in CAPABILITIES:
            if self.export_only:
                states[capability] = "unverified"
                continue
            if capability == "execute":
                states[capability] = "supported"
            elif capability == "canonical_transpile":
                states[capability] = "supported"
            elif capability.startswith("function_"):
                name = capability.removeprefix("function_")
                rule = self.function_map.get(name)
                states[capability] = (
                    "supported" if rule is not None and rule.executable else "refused"
                )
            elif capability == "decimal_exact":
                states[capability] = (
                    "supported" if "DECIMAL" in self.type_map["decimal"] else "degraded"
                )
            elif capability == "timestamp_type":
                states[capability] = (
                    "supported"
                    if self.type_map["timestamp"] == "TIMESTAMP"
                    else "degraded"
                )
            else:
                # Window functions and CTEs are covered by the cross-engine
                # case file; a case that stops passing removes the evidence
                # for the claim, which the report exposes by qid.
                states[capability] = "supported"
        return states


def function_name(node: exp.Func) -> str:
    """The contract vocabulary name of one AST function node."""
    raw = (
        node.name.lower()
        if isinstance(node, exp.Anonymous)
        else type(node).sql_name().lower()
    )
    return _AST_FUNCTION_NAMES.get(raw, raw)


def functions_in(tree: exp.Expression) -> tuple[str, ...]:
    """Distinct callable names of the canonical tree, in first-visit
    order. Used by the first gate, where the AST is still the source
    dialect's own model."""
    return tuple(
        dict.fromkeys(
            function_name(node)
            for node in tree.walk()
            if isinstance(node, exp.Func) and not isinstance(node, _STRUCTURAL_FUNCS)
        )
    )


def rendered_functions(sql: str) -> tuple[str, ...]:
    """Distinct call spellings in the target text. A dialect writer can
    emit a function the canonical tree never named; checking the rendered
    spelling is the only gate that sees it."""
    names = (match.lower() for match in _FUNCTION_CALL.findall(sql))
    return tuple(
        dict.fromkeys(
            _AST_FUNCTION_NAMES.get(name, name)
            for name in names
            if name not in _NON_FUNCTION_KEYWORDS
        )
    )


def _parse(sql: str, dialect: str, where: str) -> exp.Expression:
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except (ParseError, ValueError, TypeError) as exc:
        raise ConnectorError(
            "engine_error",
            f"{where} 无法按 {dialect} 解析",
            "检查规范 SQL 的形态，或先修正生成链路",
        ) from exc
    if tree is None:
        raise ConnectorError("engine_error", f"{where} 为空", "连接器要求单条非空语句")
    return tree


def translate(sql: str, profile: DialectProfile) -> str:
    """Canonical SQL -> target SQL, with two capability gates.

    Refusals name the function and never echo the statement: a diagnostic
    that repeats the SQL may carry identifiers or literals the caller is
    not allowed to see in a log.
    """
    if profile.export_only:
        raise ConnectorError(
            "export_only",
            f"{profile.name} 只登记了文本出口，没有可执行连接器",
            "改用已接入的执行引擎，或先为该方言实现并实测一个连接器",
        )
    source_tree = _parse(sql, DEFAULT_DIALECT, "规范 SQL")
    for name in functions_in(source_tree):
        rule = profile.rule(name)
        if rule is None:
            raise ConnectorError(
                "unmapped_function",
                f"目标库 {profile.name} 未登记函数 {name!r}",
                "在 profile.function_map 中登记该函数的能力判定后再执行",
            )
        if rule.strategy == "refuse":
            raise ConnectorError(
                "unsupported_function",
                f"目标库 {profile.name} 不支持函数 {name!r}",
                rule.hint,
            )
    rendered = source_tree.sql(dialect=profile.dialect)
    # Parsing the result is a shape check: a renderer that produced empty
    # or unparseable text must not reach an engine. Function capability is
    # decided on spellings, for the reason documented at _FUNCTION_CALL.
    _parse(rendered, profile.dialect, "转译产物")
    for name in rendered_functions(rendered):
        if name not in profile.executable_functions:
            raise ConnectorError(
                "target_function_unavailable",
                f"转译产物含目标库 {profile.name} 无法执行的函数 {name!r}",
                "用目标库已有等价函数改写，或把该函数登记为拒绝",
            )
    return rendered


def _rule_from(source: str, record: dict[str, Any]) -> FunctionRule:
    _reject_unknown(record, _RULE_KEYS, f"function {source!r}")
    return FunctionRule(
        source=source,
        strategy=str(record["strategy"]),
        target=str(record.get("target", "")),
        note=str(record.get("note", "")),
        hint=str(record.get("hint", "")),
    )


def _profile_from(name: str, record: dict[str, Any]) -> DialectProfile:
    _reject_unknown(record, _PROFILE_KEYS, f"profile {name!r}")
    if str(record["name"]) != name:
        raise ProfileError(f"profile {name!r}: name field disagrees with its key")
    if record["quote_style"] not in QUOTE_STYLES:
        raise ProfileError(f"profile {name!r}: unknown quote_style")
    if record["limit_style"] not in LIMIT_STYLES:
        raise ProfileError(f"profile {name!r}: unknown limit_style")
    type_map = {str(k): str(v) for k, v in dict(record["type_map"]).items()}
    if frozenset(type_map) != frozenset(TYPE_FAMILIES):
        raise ProfileError(
            f"profile {name!r}: type_map keys must match the contract's "
            f"type families {sorted(TYPE_FAMILIES)}"
        )
    function_map = {
        str(source): _rule_from(str(source), dict(rule))
        for source, rule in dict(record["function_map"]).items()
    }
    return DialectProfile(
        name=name,
        dialect=str(record["dialect"]),
        quote_style=str(record["quote_style"]),
        limit_style=str(record["limit_style"]),
        type_map=MappingProxyType(type_map),
        executable_functions=frozenset(
            str(item) for item in record["executable_functions"]
        ),
        function_map=MappingProxyType(function_map),
        export_only=bool(record.get("export_only", False)),
        note=str(record.get("note", "")),
    )


def load_profiles(path: Path | None = None) -> MappingProxyType[str, DialectProfile]:
    """Strict load. An unknown key, a missing type family, a refusal with
    no hint and a name mismatch all fail at assembly, because a gap in a
    capability table is otherwise indistinguishable from a permission."""
    source = path or DEFAULT_PROFILES
    raw = yaml.safe_load(source.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ProfileError("profiles file must be a mapping")
    _reject_unknown(
        raw,
        frozenset({"schema_version", "canonical_dialect", "profiles"}),
        "profiles file",
    )
    if raw.get("schema_version") != 1:
        raise ProfileError(f"unsupported profiles schema {raw.get('schema_version')!r}")
    if raw.get("canonical_dialect") != DEFAULT_DIALECT:
        raise ProfileError(
            "canonical_dialect must match the generator's default dialect"
        )
    profiles = {
        str(name): _profile_from(str(name), dict(record))
        for name, record in dict(raw["profiles"]).items()
    }
    if not profiles:
        raise ProfileError("profiles file declares no profile")
    return MappingProxyType(profiles)


def capability_matrix(
    profiles: MappingProxyType[str, DialectProfile],
) -> dict[str, dict[str, CapabilityState]]:
    """Capability x source. An `unverified` cell is a declared absence of
    evidence, not a claim of support."""
    return {
        capability: {
            name: profile.capabilities()[capability]
            for name, profile in profiles.items()
        }
        for capability in CAPABILITIES
    }


def with_rule(
    profile: DialectProfile, source: str, rule: FunctionRule
) -> DialectProfile:
    """A profile copy with one rule replaced. The demo uses it to show
    that the second gate holds even when a caller weakens the first one;
    production code has no reason to call it."""
    rules = dict(profile.function_map)
    rules[source] = rule
    return replace(profile, function_map=MappingProxyType(rules))


__all__ = [
    "DEFAULT_PROFILES",
    "STRATEGIES",
    "CapabilityState",
    "DialectProfile",
    "FunctionRule",
    "ProfileError",
    "Strategy",
    "capability_matrix",
    "function_name",
    "functions_in",
    "load_profiles",
    "rendered_functions",
    "translate",
    "with_rule",
]

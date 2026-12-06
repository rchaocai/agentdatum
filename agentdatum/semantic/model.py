"""The semantic model: five constructs, one manifest, one validator.

The glossary of ch09 supplied meaning as prose. Prose is advice: the
model reads it or does not, and E2 recorded both outcomes on the same
question. This module upgrades meaning from advice to a contract —
machine-checkable references, typed join keys, aggregation spelled out —
so that a consumer can be *made* to obey it: a compiler that only reads
Metric definitions cannot sidestep a caliber the way it can skip a
paragraph.

Shape errors die at construction (a Metric whose aggregation is not in
the vocabulary never becomes an object); reference errors die at
assembly (validate_manifest walks the graph and lists every broken
link). The validator also faces outward when handed the two worlds the
manifest points into: the physical catalog (does the declared column
still exist on the declared table?) and the pool of execution-verified
queries (does a View's query_ref still resolve?). A contract that
cannot see those worlds can only promise internal consistency; drift
between contract and database is exactly what the assembly gate exists
to catch.
"""

from __future__ import annotations

import re
from collections.abc import Container, Mapping, Sequence
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Literal, cast

import yaml

from agentdatum.semantic.policy import (
    ColumnPolicy,
    Policy,
    RowPolicy,
    TablePolicy,
    policy_from_dict,
    validate_policies,
)

# ---------------------------------------------------------------------------
# Vocabularies
# ---------------------------------------------------------------------------

# The contract speaks its own type names — five families cover every
# column the book's data uses. Comparing families (not spellings) is what
# makes "float" join-compatible with DuckDB's DOUBLE while an integer key
# next to a float key stays a violation.
TYPE_FAMILIES: dict[str, frozenset[str]] = {
    "integer": frozenset({"integer", "int", "bigint", "smallint", "tinyint"}),
    "decimal": frozenset({"decimal", "numeric"}),
    "float": frozenset({"float", "double", "real"}),
    "varchar": frozenset({"varchar", "text", "string", "char"}),
    "timestamp": frozenset({"timestamp", "timestamptz", "datetime"}),
    "date": frozenset({"date"}),
    "boolean": frozenset({"boolean", "bool"}),
}

AGGREGATIONS = ("sum", "count", "count_distinct", "avg", "min", "max", "none")
CARDINALITIES = (
    "one_to_one",
    "one_to_many",
    "many_to_one",
    "many_to_many",
)

# Policies entered the contract in ch22; calibers joined it in ch23. A
# file written for an older layout is still readable, but a writer
# stamps v3. A caliber is not a prompt hint: it declares which terms
# have more than one honest reading, and which reading is the default
# when the user does not answer.
SCHEMA_VERSION = 3

# Bare identifiers inside a calculated column's expression. Dotted refs
# never appear there (they are same-model), so the scanner must tell
# column names apart from SQL words — the vocabulary is small, and an
# unknown function name reads as a column reference and fails loudly
# rather than passing silently. That is the conservative direction.
_SQL_WORDS = frozenset(
    {
        "and",
        "as",
        "between",
        "case",
        "cast",
        "coalesce",
        "count",
        "distinct",
        "else",
        "end",
        "false",
        "in",
        "is",
        "like",
        "lower",
        "max",
        "min",
        "not",
        "null",
        "or",
        "round",
        "sum",
        "then",
        "true",
        "upper",
        "avg",
        "abs",
        "when",
    }
)
_MODEL_REF = re.compile(r"\b([A-Za-z_]\w*)\.([A-Za-z_]\w*)\b")
_BARE_IDENT = re.compile(r"\b[A-Za-z_]\w*\b")


class ManifestError(ValueError):
    """A malformed manifest file, or one the assembly gate refused."""


# ---------------------------------------------------------------------------
# The five constructs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Column:
    """One column as the contract sees it: a logical type, an optional
    derived expression (in terms of this model's other columns), and a
    note carrying the caliber facts — units, enum spellings, the NULL
    corner. The note is the glossary's content with an address."""

    name: str
    type: str
    expression: str | None = None
    note: str = ""

    def __post_init__(self) -> None:
        if not self.name:
            raise ManifestError("column name must not be empty")
        if self.type not in TYPE_FAMILIES:
            known = "/".join(TYPE_FAMILIES)
            raise ManifestError(
                f"column {self.name!r}: unknown type {self.type!r} "
                f"(known families: {known})"
            )
        if self.expression is not None and not self.expression.strip():
            raise ManifestError(
                f"column {self.name!r}: expression, when present, must be non-empty"
            )


@dataclass(frozen=True)
class SemanticModel:
    """The semantic wrapper of one physical table: `table_reference` is
    the address (where the data lives), `columns` is the meaning (what
    the contract says each field is). Renaming the physical table or
    moving it changes the reference, never the semantics."""

    name: str
    table_reference: str
    columns: tuple[Column, ...] = ()

    def __post_init__(self) -> None:
        if not self.name:
            raise ManifestError("model name must not be empty")
        if not self.table_reference:
            raise ManifestError(
                f"model {self.name!r}: table_reference must not be empty"
            )

    def column(self, name: str) -> Column | None:
        for column in self.columns:
            if column.name == name:
                return column
        return None


@dataclass(frozen=True)
class JoinKey:
    """One column pair a relationship joins on. Typed on both sides so
    the validator can insist the families match."""

    left: str
    right: str

    def __post_init__(self) -> None:
        if not self.left or not self.right:
            raise ManifestError("join key columns must not be empty")


@dataclass(frozen=True)
class Relationship:
    """How two models connect: the join keys and the cardinality, read
    left-to-right (orders→customers many_to_one: many orders, one
    customer). The join is declared once here instead of being guessed
    per query."""

    name: str
    left: str
    right: str
    join_keys: tuple[JoinKey, ...]
    cardinality: str

    def __post_init__(self) -> None:
        if not self.name:
            raise ManifestError("relationship name must not be empty")
        if not self.left or not self.right:
            raise ManifestError(f"relationship {self.name!r}: both sides must be named")
        if self.cardinality not in CARDINALITIES:
            known = "/".join(CARDINALITIES)
            raise ManifestError(
                f"relationship {self.name!r}: unknown cardinality "
                f"{self.cardinality!r} (known: {known})"
            )
        if not self.join_keys:
            raise ManifestError(
                f"relationship {self.name!r}: at least one join key is required"
            )


@dataclass(frozen=True)
class Metric:
    """A business measure with its caliber fixed as an expression over
    model-qualified columns (orders.amt, never a bare physical path), the
    aggregation that folds rows, and the dimensions it may legally be
    grouped by. Filters live inside the expression (CASE WHEN), so the
    caliber travels with the metric wherever it is referenced."""

    name: str
    expression: str
    aggregation: str
    allowed_dimensions: tuple[str, ...] = ()
    note: str = ""

    def __post_init__(self) -> None:
        if not self.name:
            raise ManifestError("metric name must not be empty")
        if not self.expression.strip():
            raise ManifestError(f"metric {self.name!r}: expression must be non-empty")
        if self.aggregation not in AGGREGATIONS:
            known = "/".join(AGGREGATIONS)
            raise ManifestError(
                f"metric {self.name!r}: unknown aggregation {self.aggregation!r} "
                f"(known: {known})"
            )


@dataclass(frozen=True)
class View:
    """A named handle on one execution-verified query (query_ref is its
    id in the golden pool). Reuse instead of re-derivation: the answer
    has already survived the judge."""

    name: str
    query_ref: str
    note: str = ""

    def __post_init__(self) -> None:
        if not self.name:
            raise ManifestError("view name must not be empty")
        if not self.query_ref:
            raise ManifestError(f"view {self.name!r}: query_ref must not be empty")


@dataclass(frozen=True)
class CaliberOption:
    """One honest reading of a business term. `label` is what the user
    sees; `value` is the fact the compiler or the caliber note consumes,
    never prose the model is asked to interpret again."""

    label: str
    value: str
    description: str = ""

    def __post_init__(self) -> None:
        if not self.label.strip() or not self.value.strip():
            raise ManifestError("caliber option needs both a label and a value")

    def to_dict(self) -> dict:
        return {
            "label": self.label,
            "value": self.value,
            **({"description": self.description} if self.description else {}),
        }


@dataclass(frozen=True)
class Caliber:
    """A declared ambiguity, with its options and an optional default.

    `kind` is the attribution the detector writes into its event: a term
    outside the metric contract, or a time/grain phrase with no bound
    window. `settled` and `default` are deliberately different facts:
    a settled caliber has one agreed reading and is never asked about,
    while `default` is only the fallback when a question was asked and
    the user declined to choose. Collapsing them would either make the
    system ask about a convention it already knows, or leave a declined
    question with no honest way out.
    """

    term: str
    kind: Literal["term", "time"]
    options: tuple[CaliberOption, ...]
    aliases: tuple[str, ...] = ()
    default: str | None = None
    settled: bool = False
    note: str = ""

    def __post_init__(self) -> None:
        if not self.term.strip():
            raise ManifestError("caliber term must not be empty")
        if self.kind not in ("term", "time"):
            raise ManifestError(f"caliber {self.term!r}: unknown kind {self.kind!r}")
        # Two to four, the same bound the option-dialogue schema holds:
        # one option is not a choice, five is a questionnaire.
        if not 2 <= len(self.options) <= 4:
            raise ManifestError(
                f"caliber {self.term!r}: needs 2-4 options, got {len(self.options)}"
            )
        labels = [option.label for option in self.options]
        values = [option.value for option in self.options]
        if len(set(labels)) != len(labels) or len(set(values)) != len(values):
            raise ManifestError(
                f"caliber {self.term!r}: option labels and values must be unique"
            )
        if self.default is not None and self.default not in values:
            raise ManifestError(
                f"caliber {self.term!r}: default {self.default!r} "
                "is not an option value"
            )
        if self.settled and self.default is None:
            raise ManifestError(
                f"caliber {self.term!r}: settled needs a default reading to apply"
            )

    def phrases(self) -> tuple[str, ...]:
        return (self.term, *self.aliases)

    def to_dict(self) -> dict:
        return {
            "term": self.term,
            "kind": self.kind,
            **({"aliases": list(self.aliases)} if self.aliases else {}),
            "options": [option.to_dict() for option in self.options],
            **({"default": self.default} if self.default is not None else {}),
            **({"settled": self.settled} if self.settled else {}),
            **({"note": self.note} if self.note else {}),
        }


# ---------------------------------------------------------------------------
# The aggregate root
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Manifest:
    """Everything above in one reviewable unit, with a schema_version so
    a future layout change can be detected instead of misparsed.

    `policies` joined the aggregate root in ch22. A rule is not runtime
    configuration: it is part of the same file, loaded by the same strict
    reader and gated by the same assembly check as a metric or a join.
    Changing who may see a column is therefore a contract change.

    `calibers` joined it in ch23 for the same reason. Which business
    terms have two honest readings, and which reading applies when the
    user stays silent, are facts about the data domain — not a wording
    choice the model should make afresh in every conversation."""

    name: str
    schema_version: int = SCHEMA_VERSION
    models: tuple[SemanticModel, ...] = ()
    relationships: tuple[Relationship, ...] = ()
    metrics: tuple[Metric, ...] = ()
    views: tuple[View, ...] = ()
    policies: tuple[Policy, ...] = ()
    calibers: tuple[Caliber, ...] = ()

    def model(self, name: str) -> SemanticModel | None:
        for model in self.models:
            if model.name == name:
                return model
        return None

    def metric(self, name: str) -> Metric | None:
        for metric in self.metrics:
            if metric.name == name:
                return metric
        return None


class ManifestBuilder:
    """Fluent construction: every method returns self, so a manifest can
    be written as one readable chain. `.model()` opens a model cursor
    that `.ref()`/`.column()` fill and the next `.model()` or `.build()`
    commits. Metrics, relationships and views are manifest-level and can
    appear anywhere in the chain."""

    def __init__(self, name: str, *, schema_version: int = SCHEMA_VERSION) -> None:
        self._name = name
        self._schema_version = schema_version
        self._models: list[SemanticModel] = []
        self._relationships: list[Relationship] = []
        self._metrics: list[Metric] = []
        self._views: list[View] = []
        self._policies: list[Policy] = []
        self._calibers: list[Caliber] = []
        self._cursor_name: str | None = None
        self._cursor_ref: str | None = None
        self._cursor_columns: list[Column] = []

    def model(self, name: str) -> ManifestBuilder:
        self._commit_cursor()
        self._cursor_name = name
        self._cursor_ref = None
        self._cursor_columns = []
        return self

    def ref(self, table_reference: str) -> ManifestBuilder:
        if self._cursor_name is None:
            raise ManifestError("ref() needs an open model cursor (call model() first)")
        self._cursor_ref = table_reference
        return self

    def column(
        self,
        name: str,
        type: str,
        *,
        expression: str | None = None,
        note: str = "",
    ) -> ManifestBuilder:
        if self._cursor_name is None:
            raise ManifestError(
                "column() needs an open model cursor (call model() first)"
            )
        self._cursor_columns.append(
            Column(name, type, expression=expression, note=note)
        )
        return self

    def metric(
        self,
        name: str,
        expression: str,
        aggregation: str,
        allowed_dimensions: Sequence[str] = (),
        note: str = "",
    ) -> ManifestBuilder:
        self._metrics.append(
            Metric(
                name,
                expression,
                aggregation,
                tuple(allowed_dimensions),
                note=note,
            )
        )
        return self

    def relationship(
        self,
        name: str,
        left: str,
        right: str,
        join_keys: Sequence[tuple[str, str]],
        cardinality: str,
    ) -> ManifestBuilder:
        self._relationships.append(
            Relationship(
                name,
                left,
                right,
                tuple(JoinKey(lft, rgt) for lft, rgt in join_keys),
                cardinality,
            )
        )
        return self

    def view(self, name: str, query_ref: str, *, note: str = "") -> ManifestBuilder:
        self._views.append(View(name, query_ref, note=note))
        return self

    def policy(self, rule: Policy) -> ManifestBuilder:
        self._policies.append(rule)
        return self

    def caliber(self, rule: Caliber) -> ManifestBuilder:
        self._calibers.append(rule)
        return self

    def build(self) -> Manifest:
        self._commit_cursor()
        return Manifest(
            name=self._name,
            schema_version=self._schema_version,
            models=tuple(self._models),
            relationships=tuple(self._relationships),
            metrics=tuple(self._metrics),
            views=tuple(self._views),
            policies=tuple(self._policies),
            calibers=tuple(self._calibers),
        )

    def _commit_cursor(self) -> None:
        if self._cursor_name is None:
            return
        if self._cursor_ref is None:
            raise ManifestError(
                f"model {self._cursor_name!r}: ref() was never called "
                "(table_reference is required)"
            )
        self._models.append(
            SemanticModel(
                self._cursor_name, self._cursor_ref, tuple(self._cursor_columns)
            )
        )
        self._cursor_name = None
        self._cursor_ref = None
        self._cursor_columns = []


# ---------------------------------------------------------------------------
# YAML: the file is the source, the objects are derived
# ---------------------------------------------------------------------------

_MODEL_KEYS = {"name", "table_reference", "columns"}
_COLUMN_KEYS = {"name", "type", "expression", "note"}
_RELATIONSHIP_KEYS = {"name", "left", "right", "join_keys", "cardinality"}
_JOIN_KEY_KEYS = {"left", "right"}
_METRIC_KEYS = {"name", "expression", "aggregation", "allowed_dimensions", "note"}
_VIEW_KEYS = {"name", "query_ref", "note"}
_CALIBER_KEYS = {"term", "kind", "aliases", "options", "default", "settled", "note"}
_CALIBER_OPTION_KEYS = {"label", "value", "description"}
_MANIFEST_KEYS = {
    "schema_version",
    "name",
    "models",
    "relationships",
    "metrics",
    "views",
    "policies",
    "calibers",
}


def _check_keys(record: Mapping, allowed: set[str], path: str) -> None:
    unknown = set(record) - allowed
    if unknown:
        raise ManifestError(f"{path}: unknown key(s) {sorted(unknown)}")


def _required(record: Mapping, key: str, path: str) -> object:
    if key not in record:
        raise ManifestError(f"{path}: missing required key {key!r}")
    return record[key]


def _str(value: object, path: str) -> str:
    if not isinstance(value, str):
        raise ManifestError(f"{path}: expected a string, got {type(value).__name__}")
    return value


def caliber_from_dict(record: Mapping, path: str) -> Caliber:
    """Strict YAML decode for the calibers section. A silently dropped
    `default` would turn a settled convention into a needless question;
    a silently dropped `value` would leave an option the resolver cannot
    act on. Both mistakes would only show up as a wrong answer later."""
    _check_keys(record, _CALIBER_KEYS, path)
    term = _str(_required(record, "term", path), f"{path}.term")
    kind = _str(_required(record, "kind", path), f"{path}.kind")
    if kind not in ("term", "time"):
        raise ManifestError(f"{path}.kind: expected term/time, got {kind!r}")
    raw_options = _required(record, "options", path)
    if not isinstance(raw_options, list):
        raise ManifestError(f"{path}.options: expected a list")
    options: list[CaliberOption] = []
    for i, raw in enumerate(raw_options):
        where = f"{path}.options[{i}]"
        if not isinstance(raw, Mapping):
            raise ManifestError(f"{where}: expected a mapping")
        _check_keys(raw, _CALIBER_OPTION_KEYS, where)
        options.append(
            CaliberOption(
                _str(_required(raw, "label", where), f"{where}.label"),
                _str(_required(raw, "value", where), f"{where}.value"),
                _str(raw.get("description", ""), f"{where}.description"),
            )
        )
    raw_aliases = record.get("aliases") or []
    if not isinstance(raw_aliases, list):
        raise ManifestError(f"{path}.aliases: expected a list")
    aliases = tuple(
        _str(alias, f"{path}.aliases[{i}]") for i, alias in enumerate(raw_aliases)
    )
    default = record.get("default")
    if default is not None:
        default = _str(default, f"{path}.default")
    settled = record.get("settled", False)
    if not isinstance(settled, bool):
        raise ManifestError(f"{path}.settled: expected a boolean")
    return Caliber(
        term,
        cast(Literal["term", "time"], kind),
        tuple(options),
        aliases,
        default,
        settled,
        _str(record.get("note", ""), f"{path}.note"),
    )


def load_manifest(path: Path) -> Manifest:
    """Parse YAML into a Manifest. ch29 also loads a contract from a
    directory of files; both readers call manifest_from_dict so a split
    contract cannot drift into a second set of decoding rules."""

    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return manifest_from_dict(data, path.name)


def manifest_from_dict(data: object, path: str) -> Manifest:
    """Strict decode for one merged mapping, whatever its file layout.

    Rejecting anything the dataclasses cannot honestly represent —
    unknown keys, missing keys, wrong shapes — is what makes a contract
    reviewable: a typo'd key silently ignored is a contract that says
    something its author never wrote. A directory loader merges its
    shards into exactly this shape before calling here.
    """

    if not isinstance(data, dict):
        raise ManifestError(f"{path}: the file must be a mapping at the top level")
    _check_keys(data, _MANIFEST_KEYS, path)
    name = _str(_required(data, "name", path), f"{path}.name")
    schema_version = data.get("schema_version", SCHEMA_VERSION)
    if not isinstance(schema_version, int):
        raise ManifestError(f"{path}.schema_version: expected an integer")

    models: list[SemanticModel] = []
    for i, rec in enumerate(data.get("models") or []):
        where = f"{path}.models[{i}]"
        _check_keys(rec, _MODEL_KEYS, where)
        columns = []
        for j, col in enumerate(rec.get("columns") or []):
            col_path = f"{where}.columns[{j}]"
            _check_keys(col, _COLUMN_KEYS, col_path)
            columns.append(
                Column(
                    name=_str(_required(col, "name", col_path), f"{col_path}.name"),
                    type=_str(_required(col, "type", col_path), f"{col_path}.type"),
                    expression=col.get("expression"),
                    note=col.get("note", ""),
                )
            )
        models.append(
            SemanticModel(
                name=_str(_required(rec, "name", where), f"{where}.name"),
                table_reference=_str(
                    _required(rec, "table_reference", where), f"{where}.table_reference"
                ),
                columns=tuple(columns),
            )
        )

    relationships: list[Relationship] = []
    for i, rec in enumerate(data.get("relationships") or []):
        where = f"{path}.relationships[{i}]"
        _check_keys(rec, _RELATIONSHIP_KEYS, where)
        keys = []
        for j, pair in enumerate(rec.get("join_keys") or []):
            key_path = f"{where}.join_keys[{j}]"
            _check_keys(pair, _JOIN_KEY_KEYS, key_path)
            keys.append(
                JoinKey(
                    left=_str(_required(pair, "left", key_path), f"{key_path}.left"),
                    right=_str(_required(pair, "right", key_path), f"{key_path}.right"),
                )
            )
        relationships.append(
            Relationship(
                name=_str(_required(rec, "name", where), f"{where}.name"),
                left=_str(_required(rec, "left", where), f"{where}.left"),
                right=_str(_required(rec, "right", where), f"{where}.right"),
                join_keys=tuple(keys),
                cardinality=_str(
                    _required(rec, "cardinality", where), f"{where}.cardinality"
                ),
            )
        )

    metrics: list[Metric] = []
    for i, rec in enumerate(data.get("metrics") or []):
        where = f"{path}.metrics[{i}]"
        _check_keys(rec, _METRIC_KEYS, where)
        dims = rec.get("allowed_dimensions") or []
        if not isinstance(dims, list):
            raise ManifestError(f"{where}.allowed_dimensions: expected a list")
        metrics.append(
            Metric(
                name=_str(_required(rec, "name", where), f"{where}.name"),
                expression=_str(
                    _required(rec, "expression", where), f"{where}.expression"
                ),
                aggregation=_str(
                    _required(rec, "aggregation", where), f"{where}.aggregation"
                ),
                allowed_dimensions=tuple(
                    _str(d, f"{where}.allowed_dimensions[{k}]")
                    for k, d in enumerate(dims)
                ),
                note=rec.get("note", ""),
            )
        )

    views: list[View] = []
    for i, rec in enumerate(data.get("views") or []):
        where = f"{path}.views[{i}]"
        _check_keys(rec, _VIEW_KEYS, where)
        views.append(
            View(
                name=_str(_required(rec, "name", where), f"{where}.name"),
                query_ref=_str(
                    _required(rec, "query_ref", where), f"{where}.query_ref"
                ),
                note=rec.get("note", ""),
            )
        )

    policies: list[Policy] = []
    for i, rec in enumerate(data.get("policies") or []):
        where = f"{path}.policies[{i}]"
        policies.append(policy_from_dict(rec, where))

    calibers: list[Caliber] = []
    for i, rec in enumerate(data.get("calibers") or []):
        where = f"{path}.calibers[{i}]"
        calibers.append(caliber_from_dict(rec, where))

    return Manifest(
        name=name,
        schema_version=schema_version,
        models=tuple(models),
        relationships=tuple(relationships),
        metrics=tuple(metrics),
        views=tuple(views),
        policies=tuple(policies),
        calibers=tuple(calibers),
    )


def manifest_to_dict(manifest: Manifest) -> dict:
    """The inverse of load_manifest: emit only keys that carry content, so
    a round-trip re-reads equal. This is what `git diff` reviews."""

    def column_dict(column: Column) -> dict:
        rec: dict = {"name": column.name, "type": column.type}
        if column.expression is not None:
            rec["expression"] = column.expression
        if column.note:
            rec["note"] = column.note
        return rec

    return {
        "schema_version": manifest.schema_version,
        "name": manifest.name,
        "models": [
            {
                "name": model.name,
                "table_reference": model.table_reference,
                "columns": [column_dict(c) for c in model.columns],
            }
            for model in manifest.models
        ],
        "relationships": [
            {
                "name": rel.name,
                "left": rel.left,
                "right": rel.right,
                "join_keys": [
                    {"left": k.left, "right": k.right} for k in rel.join_keys
                ],
                "cardinality": rel.cardinality,
            }
            for rel in manifest.relationships
        ],
        "metrics": [
            {
                "name": m.name,
                "expression": m.expression,
                "aggregation": m.aggregation,
                **(
                    {"allowed_dimensions": list(m.allowed_dimensions)}
                    if m.allowed_dimensions
                    else {}
                ),
                **({"note": m.note} if m.note else {}),
            }
            for m in manifest.metrics
        ],
        "views": [
            {
                "name": v.name,
                "query_ref": v.query_ref,
                **({"note": v.note} if v.note else {}),
            }
            for v in manifest.views
        ],
        **(
            {"policies": [rule.to_dict() for rule in manifest.policies]}
            if manifest.policies
            else {}
        ),
        **(
            {"calibers": [rule.to_dict() for rule in manifest.calibers]}
            if manifest.calibers
            else {}
        ),
    }


def dump_manifest(manifest: Manifest, path: Path) -> None:
    path.write_text(
        yaml.safe_dump(
            manifest_to_dict(manifest), allow_unicode=True, sort_keys=False, width=88
        ),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Referential integrity
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Violation:
    """One broken link in the contract graph, written to be acted on: the
    path, what is wrong, and the fix. Same three-part shape the tool
    contract's rejections use (ch07) — a message the reader can correct
    from, not a traceback for a human to decode."""

    path: str
    problem: str
    fix: str


def _family(declared: str) -> str | None:
    return declared if declared in TYPE_FAMILIES else None


def _physical_family(data_type: str) -> str | None:
    # DuckDB reports e.g. DECIMAL(18,3); the family name is the head.
    head = re.match(r"\w+", data_type)
    if head is None:
        return None
    name = head.group(0).lower()
    for family, members in TYPE_FAMILIES.items():
        if name in members:
            return family
    return None


def validate_manifest(
    manifest: Manifest,
    *,
    catalog: Mapping[str, Mapping[str, str]] | None = None,
    query_ids: Container[str] | None = None,
) -> list[Violation]:
    """Walk the contract's reference graph and list every broken link.

    Always checked: duplicates, relationship endpoints and join-key
    columns (with matching type families), metric expression references,
    dimension references. Checked when the outside world is supplied:
    the physical catalog (declared tables and columns must still exist,
    with a compatible family) and the verified-query pool (every view's
    query_ref must resolve). The validator never mutates and never
    guesses — a missing fact is reported, not patched."""

    violations: list[Violation] = []
    models = {m.name: m for m in manifest.models}

    seen: set[str] = set()
    for model in manifest.models:
        if model.name in seen:
            violations.append(
                Violation(
                    f"model:{model.name}",
                    f"模型名 {model.name!r} 重复声明",
                    f"合并两个 {model.name!r} 模型，或给其中一个改名",
                )
            )
        seen.add(model.name)
        col_seen: set[str] = set()
        for column in model.columns:
            if column.name in col_seen:
                violations.append(
                    Violation(
                        f"model:{model.name}.column:{column.name}",
                        f"模型 {model.name} 内列名 {column.name!r} 重复",
                        "删除重复列声明，或用表达式派生不同名的列",
                    )
                )
            col_seen.add(column.name)
            if column.expression is None:
                continue
            refs = {
                token
                for token in _BARE_IDENT.findall(column.expression)
                if token.lower() not in _SQL_WORDS
            }
            for ref in sorted(refs):
                if ref == column.name:
                    violations.append(
                        Violation(
                            f"model:{model.name}.column:{column.name}.expression",
                            f"计算列 {column.name!r} 的表达式引用了自己",
                            "改写表达式，只引用本模型的其他列",
                        )
                    )
                elif ref not in col_seen:
                    violations.append(
                        Violation(
                            f"model:{model.name}.column:{column.name}.expression",
                            f"表达式引用 {ref!r}，但模型 {model.name} 没有这个列",
                            f"在 model:{model.name} 声明列 {ref!r}，或改写表达式",
                        )
                    )

    seen_rel: set[str] = set()
    for rel in manifest.relationships:
        if rel.name in seen_rel:
            violations.append(
                Violation(
                    f"relationship:{rel.name}",
                    f"关系名 {rel.name!r} 重复声明",
                    "给每条关系唯一的名字",
                )
            )
        seen_rel.add(rel.name)
        left = models.get(rel.left)
        right = models.get(rel.right)
        if left is None:
            violations.append(
                Violation(
                    f"relationship:{rel.name}.left",
                    f"关系左端模型 {rel.left!r} 不存在",
                    f"先声明 model:{rel.left}，或改正左端名字",
                )
            )
        if right is None:
            violations.append(
                Violation(
                    f"relationship:{rel.name}.right",
                    f"关系右端模型 {rel.right!r} 不存在",
                    f"先声明 model:{rel.right}，或改正右端名字",
                )
            )
        for i, key in enumerate(rel.join_keys):
            # Each side is checked against its own model when that model
            # exists: a missing endpoint must not also hide the broken
            # keys of the side that is present.
            left_col = left.column(key.left) if left is not None else None
            right_col = right.column(key.right) if right is not None else None
            if left is not None and left_col is None:
                violations.append(
                    Violation(
                        f"relationship:{rel.name}.join_keys[{i}].left",
                        f"模型 {rel.left} 没有列 {key.left!r}",
                        f"在 model:{rel.left} 声明列 {key.left!r}，或改正键名",
                    )
                )
            if right is not None and right_col is None:
                violations.append(
                    Violation(
                        f"relationship:{rel.name}.join_keys[{i}].right",
                        f"模型 {rel.right} 没有列 {key.right!r}",
                        f"在 model:{rel.right} 声明列 {key.right!r}，或改正键名",
                    )
                )
            if left_col is not None and right_col is not None:
                if _family(left_col.type) != _family(right_col.type):
                    violations.append(
                        Violation(
                            f"relationship:{rel.name}.join_keys[{i}]",
                            f"join 键类型不匹配：{rel.left}.{key.left} 是 "
                            f"{left_col.type}，"
                            f"{rel.right}.{key.right} 是 {right_col.type}",
                            "join 键两端的类型家族必须一致；若物理类型确已变更，"
                            "同时修改两侧的声明",
                        )
                    )

    seen_metric: set[str] = set()
    for metric in manifest.metrics:
        if metric.name in seen_metric:
            violations.append(
                Violation(
                    f"metric:{metric.name}",
                    f"指标名 {metric.name!r} 重复声明",
                    "一个口径一个名字；同名不同口径会各自声称正确",
                )
            )
        seen_metric.add(metric.name)
        refs = _MODEL_REF.findall(metric.expression)
        if not refs:
            violations.append(
                Violation(
                    f"metric:{metric.name}.expression",
                    "表达式没有引用任何 模型.列",
                    "指标表达式必须至少引用一个模型列（形如 orders.amt）",
                )
            )
        for model_name, column_name in refs:
            model = models.get(model_name)
            if model is None:
                violations.append(
                    Violation(
                        f"metric:{metric.name}.expression",
                        f"表达式引用模型 {model_name!r}，但它不存在",
                        f"先声明 model:{model_name}，或改正表达式里的模型名",
                    )
                )
            elif model.column(column_name) is None:
                violations.append(
                    Violation(
                        f"metric:{metric.name}.expression",
                        f"表达式引用 {model_name}.{column_name}，但模型没有这个列",
                        f"在 model:{model_name} 声明列 {column_name!r}，或改正引用",
                    )
                )
        for i, dim in enumerate(metric.allowed_dimensions):
            parts = dim.split(".")
            if len(parts) != 2 or not all(parts):
                violations.append(
                    Violation(
                        f"metric:{metric.name}.allowed_dimensions[{i}]",
                        f"维度 {dim!r} 不是 模型.列 形式",
                        "维度写成 model.column，例如 orders.created_at",
                    )
                )
                continue
            model = models.get(parts[0])
            if model is None:
                violations.append(
                    Violation(
                        f"metric:{metric.name}.allowed_dimensions[{i}]",
                        f"维度引用模型 {parts[0]!r}，但它不存在",
                        f"先声明 model:{parts[0]}，或改正维度",
                    )
                )
            elif model.column(parts[1]) is None:
                violations.append(
                    Violation(
                        f"metric:{metric.name}.allowed_dimensions[{i}]",
                        f"维度引用 {parts[0]}.{parts[1]}，但模型没有这个列",
                        f"在 model:{parts[0]} 声明列 {parts[1]!r}，或改正维度",
                    )
                )

    seen_view: set[str] = set()
    for view in manifest.views:
        if view.name in seen_view:
            violations.append(
                Violation(
                    f"view:{view.name}",
                    f"视图名 {view.name!r} 重复声明",
                    "给每个视图唯一的名字",
                )
            )
        seen_view.add(view.name)
        if query_ids is not None and view.query_ref not in query_ids:
            violations.append(
                Violation(
                    f"view:{view.name}.query_ref",
                    f"引用的已验证查询 {view.query_ref!r} 不在查询池里",
                    f"把 {view.query_ref!r} 收进已验证查询池，或改指存在的查询",
                )
            )

    seen_policy: set[str] = set()
    for rule in manifest.policies:
        if rule.name in seen_policy:
            violations.append(
                Violation(
                    f"policy:{rule.name}",
                    f"策略名 {rule.name!r} 重复声明",
                    "给每条策略唯一的名字；重名会让拒绝说明指向不确定的规则",
                )
            )
        seen_policy.add(rule.name)
        if isinstance(rule, (TablePolicy, RowPolicy)):
            if models.get(rule.model) is None:
                violations.append(
                    Violation(
                        f"policy:{rule.name}.model",
                        f"策略引用模型 {rule.model!r}，但契约里没有这个模型",
                        "先声明该模型，或把策略指向契约内已有的模型",
                    )
                )
        elif isinstance(rule, ColumnPolicy):
            parts = rule.column.split(".")
            model = models.get(parts[0]) if len(parts) == 2 else None
            if model is None or model.column(parts[1]) is None:
                violations.append(
                    Violation(
                        f"policy:{rule.name}.column",
                        f"策略引用 {rule.column}，但契约里没有这个列",
                        "把列写进模型声明，或改正策略的地址",
                    )
                )

    # A caliber option is a fact the compiler will consume after the
    # user picks it. Checking its value at assembly is what stops a
    # clarification from ending in an uncompilable intent: "ask first"
    # is only useful if every answer is executable.
    seen_caliber: set[str] = set()
    for rule in manifest.calibers:
        for phrase in rule.phrases():
            if phrase in seen_caliber:
                violations.append(
                    Violation(
                        f"caliber:{rule.term}.phrase",
                        f"澄清触发词 {phrase!r} 被多条口径声明",
                        "一个词只能有一条口径声明；重复会让检测器无法归因",
                    )
                )
            seen_caliber.add(phrase)
        for option in rule.options:
            if rule.kind == "term":
                metric = manifest.metric(option.value)
                if metric is None:
                    violations.append(
                        Violation(
                            f"caliber:{rule.term}.options[{option.label}]",
                            f"选项 {option.label!r} 指向契约外指标 {option.value!r}",
                            "把选项值改成 manifest 里已声明的指标名，或先声明该指标",
                        )
                    )
                elif metric.aggregation == "none":
                    # A declared metric is not necessarily a selectable
                    # one. A composite measure needs two independent
                    # aggregation chains, which the linear plan of ch20
                    # cannot produce; offering it as an answer would turn
                    # a resolved clarification into a compile refusal.
                    violations.append(
                        Violation(
                            f"caliber:{rule.term}.options[{option.label}]",
                            f"选项 {option.label!r} 指向复合口径 {option.value!r}，"
                            "线性计划无法编译",
                            "把选项值改成可独立聚合的指标，或先把复合口径拆成独立指标",
                        )
                    )
            if rule.kind == "time" and not (
                option.value.isdigit() and int(option.value) > 0
            ):
                violations.append(
                    Violation(
                        f"caliber:{rule.term}.options[{option.label}]",
                        f"时间选项 {option.label!r} 的值 {option.value!r} 不是正的天数",
                        "时间口径的值写成整数天数，由查询侧换算成过滤窗口",
                    )
                )

    if catalog is not None:
        for model in manifest.models:
            table = catalog.get(model.table_reference)
            if table is None:
                violations.append(
                    Violation(
                        f"model:{model.name}.table_reference",
                        f"物理表 {model.table_reference!r} 不在数据库目录里",
                        "核对表名；若表已改名，更新契约的 table_reference",
                    )
                )
                continue
            for column in model.columns:
                if column.expression is not None:
                    continue  # derived columns live in the contract, not the database
                physical = table.get(column.name)
                if physical is None:
                    violations.append(
                        Violation(
                            f"model:{model.name}.column:{column.name}",
                            f"物理表 {model.table_reference} 没有列 {column.name!r}",
                            "若列已改名，更新契约并同步全部引用；若列已删除，删除声明",
                        )
                    )
                elif _physical_family(physical) != _family(column.type):
                    violations.append(
                        Violation(
                            f"model:{model.name}.column:{column.name}",
                            f"声明类型 {column.type} 与物理类型 {physical} 家族不一致",
                            "以数据库为准更新声明，或说明需要迁移",
                        )
                    )

    return violations


def render_violations(violations: Sequence[Violation]) -> str:
    lines = [f"{v.path}: {v.problem}\n  修法：{v.fix}" for v in violations]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# The two outside worlds the contract points into
# ---------------------------------------------------------------------------


def catalog_from_connection(conn: object) -> dict[str, dict[str, str]]:
    """The physical truth from information_schema: table → column → the
    engine's own type string. The manifest declares what should be
    there; this reports what actually is."""

    rows = conn.execute(
        "SELECT table_name, column_name, data_type FROM information_schema.columns"
    ).fetchall()
    catalog: dict[str, dict[str, str]] = {}
    for table, column, data_type in rows:
        catalog.setdefault(table, {})[column] = data_type
    return catalog


def assemble_manifest(path: Path, conn: object) -> Manifest:
    """Load, then gate: validate against the live catalog and refuse to
    hand back a manifest whose links are already broken. Drift between
    contract and database discovered at query time is a wrong answer
    with a confident face; discovered here, it is a build failure."""

    manifest = load_manifest(path)
    violations = validate_manifest(manifest, catalog=catalog_from_connection(conn))
    # Predicate grammar is checked here rather than in validate_manifest:
    # it needs the compiler's filter parser, and the compiler imports the
    # model. Assembly is the first point where both sides are loaded.
    violations.extend(
        Violation(
            "policy",
            problem,
            "修正 manifest 的 policies 段并重新通过装配期校验",
        )
        for problem in validate_policies(manifest)
    )
    if violations:
        raise ManifestError(
            f"manifest {path.name} 未通过装配校验（{len(violations)} 处）：\n"
            + render_violations(violations)
        )
    return manifest


def find_metric(manifest: Manifest, term: str) -> Metric | None:
    """Exact-name lookup. A miss is a clarification trigger — the caller
    must surface the known metric list, not silently fall back to raw
    SQL: a fallback path the contract cannot see would put the caliber
    back on the model's goodwill, which is the thing the contract
    retired."""

    return manifest.metric(term)


def construct_names(record: object) -> tuple[str, ...]:
    """Field names of a construct dataclass, in declaration order (used
    by the book's tables and the demo's walk)."""
    return tuple(f.name for f in fields(record))


__all__ = [
    "AGGREGATIONS",
    "CARDINALITIES",
    "Caliber",
    "CaliberOption",
    "Column",
    "ColumnPolicy",
    "JoinKey",
    "Manifest",
    "ManifestBuilder",
    "ManifestError",
    "Metric",
    "Policy",
    "RowPolicy",
    "SCHEMA_VERSION",
    "SemanticModel",
    "TYPE_FAMILIES",
    "TablePolicy",
    "View",
    "Violation",
    "assemble_manifest",
    "caliber_from_dict",
    "catalog_from_connection",
    "construct_names",
    "dump_manifest",
    "find_metric",
    "load_manifest",
    "manifest_from_dict",
    "manifest_to_dict",
    "render_violations",
    "validate_manifest",
]

"""Semantic compilation: intent -> logical plan.

ch17 made meaning a contract; this module is the consumer that cannot
sidestep it. The model's job ends at a small structured intent (which
metric, which dimensions, which filters). Everything after that is
deterministic: the metric's expression is parsed into a restricted
tree, every `model.column` reference is bound against the manifest,
calculated columns are expanded in place, the models involved are
connected by solving paths on the relationship graph, and the pieces
are assembled into a dialect-free LogicalPlan.

Three rules decide what happens when the deterministic path cannot
finish. An unknown term stops (ch17's clarification discipline). An
ambiguous path stops with both candidates, because silently taking the
first would turn determinism into a hidden bet. A caliber outside the
plan's expressive power stops by name, rather than being squeezed into
a shape that would compute something else. In each case the failure
carries a kind, a message and a fix; callers branch on `kind`.

The intent itself arrives from a model, so it meets the same argument
contract as any other tool call (ch07): unknown keys, wrong types and
out-of-range values are rejected before a compiler sees them. That is
why IntentParser hands the payload to `validate_args` instead of
trusting a dict.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, cast

from sqlglot import exp

from agentdatum.messages import ToolSpec
from agentdatum.semantic import sql as sqlfront
from agentdatum.semantic.graph import (
    PathAmbiguous,
    PathFound,
    PathNotFound,
    PathStep,
    RelationshipGraph,
)
from agentdatum.semantic.model import (
    AGGREGATIONS,
    Manifest,
    Metric,
    find_metric,
)
from agentdatum.semantic.plan import (
    Aggregate,
    Aggregation,
    ColumnRef,
    Filter,
    Join,
    JoinCondition,
    LogicalPlan,
    PlanError,
    Project,
    ProjectColumn,
    Scan,
)
from agentdatum.semantic.sql import (
    DEFAULT_FUNCTIONS,
    DEFAULT_POLICY,
    ExpressionPolicy,
    SqlglotError,
)

CompileErrorKind = Literal[
    "invalid_intent",
    "unknown_metric",
    "illegal_dimension",
    "unsupported_metric",
    "unsupported_expression",
    "dangling_reference",
    "cyclic_expression",
    "invalid_filter",
    "invalid_order",
    "ambiguous_path",
    "no_path",
    "unsafe_fanout",
]


class CompileError(ValueError):
    """A refusal with a reason a caller can act on. `kind` is a
    discriminant, `details` carries the extra facts a particular kind
    needs (both candidate paths, the list of legal dimensions, ...)."""

    def __init__(
        self,
        kind: CompileErrorKind,
        message: str,
        hint: str,
        *,
        details: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.hint = hint
        self.details = details

    def render(self) -> str:
        lines = [f"{self.kind}: {self.message}", f"fix: {self.hint}"]
        lines.extend(f"  {line}" for line in self.details)
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# The intent contract (ch07's validator, reused verbatim)
# ---------------------------------------------------------------------------

INTENT_SPEC = ToolSpec(
    name="compile_query",
    prompt_summary="把结构化意图编译成逻辑计划",
    description=(
        "把结构化意图编译成逻辑计划。指标名必须来自语义契约；维度必须在该指标"
        "允许的维度清单内；过滤条件使用受限表达式（模型.列 <比较符> 字面量）。"
    ),
    input_schema={
        "type": "object",
        "properties": {
            "metrics": {"type": "array", "items": {"type": "string"}},
            "dimensions": {"type": "array", "items": {"type": "string"}},
            "filters": {"type": "array", "items": {"type": "string"}},
            "order_by": {"type": "array", "items": {"type": "string"}},
            "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
        },
        "required": ["metrics"],
    },
)


@dataclass(frozen=True)
class Intent:
    """The wire form of what the model asked for. Strings only — no
    manifest objects — so an intent can be logged, replayed and compared
    without dragging a loaded contract into the record."""

    metrics: tuple[str, ...]
    dimensions: tuple[str, ...] = ()
    filters: tuple[str, ...] = ()
    order_by: tuple[str, ...] = ()
    limit: int | None = None

    def to_dict(self) -> dict:
        return {
            "metrics": list(self.metrics),
            "dimensions": list(self.dimensions),
            "filters": list(self.filters),
            "order_by": list(self.order_by),
            "limit": self.limit,
        }


# A dimension may address an aliased instance of a self-referencing
# model: `employees#1.name` is one self-join hop above `employees#0`.
# The five intent fields are unchanged; only a dimension's spelling
# grows a suffix. allowed_dimensions stays in base form, so the caliber
# contract does not have to enumerate every level.
_INSTANCE_REF = re.compile(r"^([A-Za-z_]\w*)#([1-9]\d*)\.([A-Za-z_]\w*)$")


def parse_instance_dimension(text: str) -> tuple[str, int, str] | None:
    """Return (base model, hop count, column) for an instance ref, or
    None when the dimension is an ordinary `model.column`."""
    match = _INSTANCE_REF.match(text)
    if match is None:
        return None
    return match.group(1), int(match.group(2)), match.group(3)


class IntentParser:
    """Validate the payload on the tool-contract door, then check the
    terms it names against the manifest. Shape first, meaning second:
    a typo'd key and an out-of-contract metric are different failures
    and should be reported by different stages."""

    def __init__(self, manifest: Manifest) -> None:
        self._manifest = manifest

    def parse(self, payload: object) -> Intent:
        # Local import: tools.py imports this module to register the
        # compile_query tool, while the intent's argument contract lives
        # there (ch07). Importing it at module scope would close a cycle.
        from agentdatum.tools import validate_args

        violations = validate_args(INTENT_SPEC, payload)
        if violations:
            raise CompileError(
                "invalid_intent",
                "；".join(v.problem for v in violations),
                "；".join(dict.fromkeys(v.retry_hint for v in violations)),
            )
        record = cast(dict, payload)
        metrics = tuple(str(m) for m in record["metrics"])
        if not metrics:
            raise CompileError(
                "invalid_intent",
                "metrics 不能为空",
                "至少给出一个契约内的指标名",
            )
        if len(metrics) != 1:
            raise CompileError(
                "unsupported_metric",
                f"一次编译一个指标，收到 {len(metrics)} 个：{', '.join(metrics)}",
                "拆成多次编译；本章的线性计划只有一条聚合链",
            )
        metric = find_metric(self._manifest, metrics[0])
        if metric is None:
            known = "、".join(m.name for m in self._manifest.metrics)
            raise CompileError(
                "unknown_metric",
                f"指标『{metrics[0]}』不在契约里",
                "补充该指标的定义，或改用契约内指标",
                details=(f"契约内指标：{known}",),
            )
        dimensions = tuple(str(d) for d in record.get("dimensions", ()))
        for text in dimensions:
            instance = parse_instance_dimension(text)
            base = f"{instance[0]}.{instance[2]}" if instance is not None else text
            try:
                ref = ColumnRef.parse(base)
            except PlanError as exc:
                raise CompileError(
                    "illegal_dimension",
                    f"维度 {text!r} 不是 模型.列 形式",
                    "维度写成 model.column，例如 customers.city",
                ) from exc
            if self._manifest.model(ref.model) is None:
                raise CompileError(
                    "illegal_dimension",
                    f"维度 {text!r} 引用了未声明的模型 {ref.model!r}",
                    "改用契约内已声明的模型",
                )
            if base not in metric.allowed_dimensions:
                allowed = "、".join(metric.allowed_dimensions) or "（该指标不允许分组）"
                raise CompileError(
                    "illegal_dimension",
                    f"指标『{metric.name}』不允许按 {text!r} 分组",
                    "从该指标允许的维度里选，或给指标补一条 allowed_dimensions",
                    details=(f"允许的维度：{allowed}",),
                )
        return Intent(
            metrics=metrics,
            dimensions=dimensions,
            filters=tuple(str(f) for f in record.get("filters", ())),
            order_by=tuple(str(o) for o in record.get("order_by", ())),
            limit=record.get("limit"),
        )


# ---------------------------------------------------------------------------
# Expression front end: SQL AST plus an explicit shape policy
# ---------------------------------------------------------------------------

# The caliber vocabulary is a policy, not a parser limitation. sqlglot
# recognises the whole SQL grammar; `ExpressionPolicy` states which of it
# the current LogicalPlan can bind. Widening the policy needs a matching
# plan node, otherwise a plan would carry a construct it cannot execute.
EXPRESSION_FUNCTIONS = DEFAULT_FUNCTIONS
EXPRESSION_POLICY = DEFAULT_POLICY

_SQL_WORDS = frozenset(
    {
        "null",
        "true",
        "false",
        "and",
        "or",
        "not",
        "is",
        "in",
        "like",
        "as",
        "case",
        "when",
        "then",
        "else",
        "end",
        "distinct",
    }
)
_BARE_IDENT = re.compile(r"\b[A-Za-z_]\w*\b")


def parse_expression(
    expression: str,
    *,
    allow_bare: bool = False,
    policy: ExpressionPolicy = DEFAULT_POLICY,
) -> exp.Expression:
    """Parse a contract expression with the real SQL grammar, then gate
    its shape. Syntax errors, unknown nodes and functions outside the
    policy share one CompileError kind: in each case the caliber is
    outside what the compiler is willing to guess about."""
    try:
        tree = sqlfront.parse(expression)
        sqlfront.check_shape(tree, expression, policy=policy, allow_bare=allow_bare)
    except SqlglotError as exc:
        raise CompileError(exc.kind, exc.message, exc.fix) from exc
    return tree


def _refs(tree: exp.Expression) -> tuple[str, ...]:
    return sqlfront.column_refs(tree)


def _aggregate_calls(tree: exp.Expression) -> tuple[str, ...]:
    return sqlfront.aggregate_calls(tree)


def render_expression_tree(
    expression: str, *, expansions: dict[str, str] | None = None
) -> str:
    """A structural view of a caliber: one line per SQL AST node, with a
    calculated column's expansion shown at the leaf it replaces."""
    tree = parse_expression(expression)
    expansions = expansions or {}
    lines: list[str] = []

    def walk(node: exp.Expression, depth: int) -> None:
        label = sqlfront.node_label(node)
        if isinstance(node, exp.Column) and node.table:
            ref = f"{node.table}.{node.name}"
            if ref in expansions:
                label += f" => {expansions[ref]}"
        lines.append("  " * depth + "+ " + label)
        for child in sqlfront.children(node):
            walk(child, depth + 1)

    walk(tree, 0)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Metric expansion: bind references, expand calculated columns
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BoundRef:
    """One reference after binding: its address, whether it was a
    calculated column, and the expression that replaces it. A plain
    column expands to itself, which keeps the substitution uniform."""

    ref: ColumnRef
    calculated: bool
    expanded: str


@dataclass(frozen=True)
class ExpandedMetric:
    """The caliber as the plan consumes it. `bound_expression` is the
    original SQL-shaped text with calculated columns replaced in place;
    `models` is the ordered set of models the expression reads."""

    name: str
    expression: str
    bound_expression: str
    refs: tuple[BoundRef, ...]
    models: tuple[str, ...]
    aggregate_calls: tuple[str, ...]
    aggregation: Aggregation


def _expand_column(
    manifest: Manifest, model_name: str, expression: str, stack: frozenset[str]
) -> str:
    """Qualify a calculated column's bare names with its own model and
    recursively expand any calculated column it refers to. The stack is
    the anti-cycle guard: a contract that makes amt_yuan depend on a
    column that depends back on amt_yuan is a compile error, not a
    recursion limit."""
    model = manifest.model(model_name)
    if model is None:  # guarded by validate_manifest; kept explicit here
        raise CompileError(
            "dangling_reference",
            f"计算列引用了未声明的模型 {model_name!r}",
            "先声明该模型",
        )
    # A calculated column obeys the same restricted grammar as a metric;
    # here bare names are legal because they address sibling columns of
    # this one model.
    parse_expression(expression, allow_bare=True)

    def substitute(match: re.Match[str]) -> str:
        token = match.group(0)
        if token in EXPRESSION_FUNCTIONS or token.lower() in _SQL_WORDS:
            return token
        column = model.column(token)
        if column is None:
            raise CompileError(
                "dangling_reference",
                f"计算列表达式引用 {token!r}，但模型 {model_name} 没有这个列",
                f"在 model:{model_name} 声明列 {token!r}",
            )
        key = f"{model_name}.{token}"
        if column.expression is None:
            return key
        if key in stack:
            raise CompileError(
                "cyclic_expression",
                f"计算列成环：{' -> '.join(sorted(stack | {key}))}",
                "改写计算列表达式，去掉相互引用",
            )
        nested = _expand_column(manifest, model_name, column.expression, stack | {key})
        return f"({nested})"

    return _BARE_IDENT.sub(substitute, expression)


def expand_calculated_column(
    manifest: Manifest, model_name: str, expression: str
) -> str:
    """Public expansion used by ch24's view builder. The result addresses
    columns as `model.column`, which is exactly the alias a safe view
    gives its physical table, so one spelling serves both lanes."""
    return _expand_column(manifest, model_name, expression, frozenset())


def expand_metric(manifest: Manifest, metric: Metric) -> ExpandedMetric:
    """Turn one Metric into a bound caliber. Compound metrics — an
    `aggregation=none` expression with two aggregate calls over
    different models — need two independent folds before they can be
    combined, and the linear plan has exactly one, so they are refused
    by name instead of being turned into a fan-out-prone join."""
    tree = parse_expression(metric.expression)
    references = _refs(tree)
    if not references:
        raise CompileError(
            "unsupported_expression",
            f"指标『{metric.name}』的表达式没有引用任何 模型.列",
            "指标表达式必须至少引用一个模型列",
        )
    calls = _aggregate_calls(tree)
    if metric.aggregation == "none":
        raise CompileError(
            "unsupported_metric",
            f"指标『{metric.name}』是复合口径"
            f"（aggregation=none，表达式含 {len(calls)} 个聚合调用）",
            "本章的线性计划只有一条聚合链；把两个聚合拆成独立指标分别编译",
            details=(
                "复合口径必须先按各自模型独立聚合再合并，"
                "直接连接 orders 与 refunds 会让退款行扇出",
            ),
        )

    bound: list[BoundRef] = []
    expansions: dict[str, str] = {}
    models: list[str] = []
    for text in references:
        ref = ColumnRef.parse(text)
        model = manifest.model(ref.model)
        if model is None:
            raise CompileError(
                "dangling_reference",
                f"指标『{metric.name}』引用了未声明的模型 {ref.model!r}",
                f"先声明 model:{ref.model}，或改正表达式",
            )
        column = model.column(ref.column)
        if column is None:
            raise CompileError(
                "dangling_reference",
                f"指标『{metric.name}』引用 {text}，但模型没有这个列",
                f"在 model:{ref.model} 声明列 {ref.column!r}",
            )
        if ref.model not in models:
            models.append(ref.model)
        if column.expression is None:
            expanded = text
        else:
            expanded = (
                "("
                + _expand_column(
                    manifest, ref.model, column.expression, frozenset({text})
                )
                + ")"
            )
            expansions[text] = expanded
        bound.append(BoundRef(ref, column.expression is not None, expanded))

    bound_expression = metric.expression
    for item in bound:
        if item.calculated:
            bound_expression = re.sub(
                r"\b" + re.escape(item.ref.render()) + r"\b",
                lambda _, replacement=item.expanded: replacement,
                bound_expression,
            )
    return ExpandedMetric(
        name=metric.name,
        expression=metric.expression,
        bound_expression=bound_expression,
        refs=tuple(bound),
        models=tuple(models),
        aggregate_calls=calls,
        aggregation=cast(Aggregation, metric.aggregation),
    )


# ---------------------------------------------------------------------------
# Filters and ordering: literals from an allowlist, never raw SQL
# ---------------------------------------------------------------------------

_FILTER = re.compile(
    r"^\s*([A-Za-z_]\w*\.[A-Za-z_]\w*)\s*"
    r"(>=|<=|!=|=|>|<|is\s+not\s+null|is\s+null)\s*(.*?)\s*$",
    re.IGNORECASE,
)
# A mixed-case enum needs a fold on the column side. The plain grammar
# alone forced the model into a loop: the rejection hint told it to write
# lower(orders.sts) = 'paid', which the parser then rejected again.
_CASEFOLD_FILTER = re.compile(
    r"^\s*lower\s*\(\s*([A-Za-z_]\w*\.[A-Za-z_]\w*)\s*\)\s*"
    r"(>=|<=|!=|=|>|<|is\s+not\s+null|is\s+null)\s*(.*?)\s*$",
    re.IGNORECASE,
)
_LITERAL = re.compile(
    r"^(?:-?\d+(?:\.\d+)?|'(?:[^']*)'|"
    r"(?:TIMESTAMP|DATE)\s+'(?:[^']*)'|null|true|false)$",
    re.IGNORECASE,
)
_ORDER = re.compile(r"^\s*(.+?)(?:\s+(asc|desc))?\s*$", re.IGNORECASE)


def parse_filter(manifest: Manifest, text: str) -> Filter:
    """One row predicate. A value must be a literal the allowlist knows;
    a subquery, a function call or a second column is refused — those
    are ways to smuggle SQL into a plan unchanged."""
    match = _FILTER.match(text)
    wrap = ""
    if match is None:
        match = _CASEFOLD_FILTER.match(text)
        if match is not None:
            wrap = "lower"
    if match is None:
        raise CompileError(
            "invalid_filter",
            f"过滤条件 {text!r} 不符合 模型.列 <比较符> 字面量",
            "例如 orders.created_at >= TIMESTAMP '2026-01-01'；"
            "枚举列可写 lower(orders.sts) = 'paid'",
        )
    column, raw_op, value = match.group(1), match.group(2).lower(), match.group(3)
    operator = " ".join(raw_op.split())
    if operator.startswith("is"):
        if value:
            raise CompileError(
                "invalid_filter",
                f"{operator} 不接受值，收到 {value!r}",
                "去掉值，或改用 = / != 与字面量比较",
            )
    elif not _LITERAL.match(value):
        raise CompileError(
            "invalid_filter",
            f"过滤值 {value!r} 不是允许的字面量",
            "只允许数字、单引号字符串、TIMESTAMP/DATE 字面量与 null/true/false",
        )
    ref = ColumnRef.parse(column)
    model = manifest.model(ref.model)
    if model is None or model.column(ref.column) is None:
        raise CompileError(
            "invalid_filter",
            f"过滤条件引用 {column}，但契约里没有这个列",
            "改用契约内已声明的 模型.列",
        )
    return Filter(ref, operator, value, wrap=wrap)  # type: ignore[arg-type]


def parse_order(text: str, dimensions: tuple[str, ...], metric_name: str) -> str:
    """An ordering term may name a dimension or the metric itself, and
    may carry ASC/DESC. Anything else would let the model choose a
    column the plan never produced."""
    match = _ORDER.match(text)
    if match is None:
        raise CompileError(
            "invalid_order",
            f"排序项 {text!r} 无法解析",
            "写成 维度名/指标名，可带 ASC 或 DESC",
        )
    name = match.group(1).strip()
    direction = (match.group(2) or "asc").upper()
    allowed = set(dimensions) | {metric_name}
    if name not in allowed:
        raise CompileError(
            "invalid_order",
            f"排序项 {name!r} 不在本计划的输出列里",
            f"输出列：{'、'.join(sorted(allowed))}",
        )
    return f"{name} {direction}"


# ---------------------------------------------------------------------------
# Join solving and plan assembly
# ---------------------------------------------------------------------------


def _to_join(step: PathStep) -> Join:
    return Join(
        relationship=step.relationship,
        left=step.source,
        right=step.target,
        conditions=tuple(JoinCondition(c.left, c.right) for c in step.conditions),
        cardinality=step.cardinality,
        direction=step.direction,
        fanout=step.fanout,
    )


def resolve_joins(
    graph: RelationshipGraph, root: str, required: tuple[str, ...]
) -> tuple[Join, ...]:
    """Connect every model the intent touched, starting at the metric's
    model. Each leg is an independent path query; shared hops are added
    once. An ambiguity stops the whole compilation and carries both
    candidate paths up, so no plan is ever built on a coin flip."""
    joins: list[Join] = []
    seen: set[tuple[str, str, str]] = set()
    connected = {root}
    for model in required:
        if model in connected:
            continue
        result = graph.find_path(root, model)
        match result:
            case PathFound(steps=steps):
                pass
            case PathAmbiguous() as ambiguous:
                raise CompileError(
                    "ambiguous_path",
                    f"从 {root} 到 {model} 有 {len(ambiguous.candidates)} 条等长路径",
                    "在契约里收窄关系，或显式指定要走的一条；编译器不替你选",
                    details=tuple(ambiguous.render().splitlines()),
                )
            case PathNotFound() as missing:
                raise CompileError(
                    "no_path",
                    f"关系图里从 {root} 到 {model} 没有路径",
                    "补一条连接这两个模型的关系，或换用同一连通分量里的维度",
                    details=(f"可达模型：{'、'.join(missing.reached) or '（无）'}",),
                )
        for step in steps:
            key = (step.relationship, step.source, step.target)
            if key in seen:
                continue
            seen.add(key)
            joins.append(_to_join(step))
            connected.add(step.source)
            connected.add(step.target)
    return tuple(joins)


class PlanBuilder:
    """Assemble the five operators. Kept as a class because the demo
    walks the stages separately; every method is a pure function of the
    manifest, the expanded caliber and the solved path."""

    def __init__(
        self, manifest: Manifest, graph: RelationshipGraph | None = None
    ) -> None:
        self._manifest = manifest
        self._graph = graph or RelationshipGraph(manifest)

    def build(self, intent: Intent) -> LogicalPlan:
        metric = find_metric(self._manifest, intent.metrics[0])
        if metric is None:
            raise CompileError(
                "unknown_metric",
                f"指标『{intent.metrics[0]}』不在契约里",
                "改用契约内指标",
            )
        expanded = expand_metric(self._manifest, metric)
        dimensions = tuple(ColumnRef.parse(d) for d in intent.dimensions)
        filters = tuple(parse_filter(self._manifest, f) for f in intent.filters)
        root = expanded.models[0]
        # An instance dimension (model#N.column) is not a new vertex:
        # it asks for N self-join hops off the scan model. Ordinary
        # dimensions and filter columns are the vertices the path
        # solver must actually reach.
        instances: dict[str, int] = {}
        required = list(expanded.models)
        for text in intent.dimensions:
            parsed = parse_instance_dimension(text)
            if parsed is not None:
                base, depth, _ = parsed
                if base != root:
                    raise CompileError(
                        "no_path",
                        f"实例维度 {text!r} 挂在 {base!r}，但扫描模型是 {root!r}",
                        "自连接实例必须挂在指标所在的模型上",
                    )
                instances[base] = max(instances.get(base, 0), depth)
                continue
            ref = ColumnRef.parse(text)
            if ref.model not in required:
                required.append(ref.model)
        for ref in (f.column for f in filters):
            if ref.model not in required:
                required.append(ref.model)
        joins = list(resolve_joins(self._graph, root, tuple(required)))
        for base, depth in sorted(instances.items()):
            relationship = self._graph.self_reference_for(base)
            if relationship is None:
                raise CompileError(
                    "no_path",
                    f"模型 {base!r} 没有自引用关系，无法展开 {depth} 跳",
                    "在契约里声明一条两端都是该模型的关系",
                )
            joins.extend(
                _to_join(step)
                for step in self._graph.self_join_path(relationship, depth)
            )
        joins = tuple(joins)

        # A fan-out hop between the metric's grain and a dimension would
        # inflate SUM/COUNT taken after the join. This chapter's minimal
        # guard is an ordering constraint in the plan, not an optimizer:
        # the fold must be taken at the metric's grain and the result
        # joined afterwards.
        has_fanout = any(join.fanout for join in joins)
        pre_aggregate = has_fanout
        fanout_safe = not has_fanout or pre_aggregate
        if not fanout_safe:
            # An invariant of every plan handed back: either the path has
            # no fan-out hop, or the aggregate carries the ordering
            # constraint. A future optimizer that can prove a rewrite
            # unsafe must fail here, not return a plausible plan.
            raise CompileError(
                "unsafe_fanout",
                f"指标『{metric.name}』的路径含扇出跳，无法在计划层保证聚合粒度",
                "收窄连接路径，或把该口径写成契约内的独立指标",
            )

        aggregate = Aggregate(
            function=expanded.aggregation,
            expression=expanded.bound_expression,
            output=metric.name,
            group_by=dimensions,
            source_model=root,
            pre_aggregate=pre_aggregate,
        )
        measure_source = (
            expanded.bound_expression
            if expanded.aggregation == "none"
            else f"{expanded.aggregation}({expanded.bound_expression})"
        )
        columns = tuple(
            ProjectColumn(d.render(), d.render(), "dimension") for d in dimensions
        ) + (ProjectColumn(metric.name, measure_source, "measure"),)
        order_by = tuple(
            parse_order(o, intent.dimensions, metric.name) for o in intent.order_by
        )
        project = Project(columns, order_by, intent.limit)
        model = self._manifest.model(root)
        if model is None:
            raise CompileError(
                "dangling_reference",
                f"扫描的模型 {root!r} 不在契约里",
                "先声明该模型",
            )
        scan = Scan(f"{root}#0" if instances else root, model.table_reference)
        return LogicalPlan(
            metric=metric.name,
            scan=scan,
            joins=joins,
            aggregate=aggregate,
            filters=filters,
            project=project,
            models=tuple(required),
            fanout_safe=fanout_safe,
        )


def compile_intent(
    manifest: Manifest,
    payload: object,
    *,
    graph: RelationshipGraph | None = None,
) -> LogicalPlan:
    """One call from a wire payload to a plan: validate, expand, solve,
    assemble. A manifest that has not gone through the assembly gate can
    still be handed here in a test; the compiler binds every reference
    itself, so a broken link is reported as a CompileError rather than
    turning into a plan."""
    intent = IntentParser(manifest).parse(payload)
    return PlanBuilder(manifest, graph).build(intent)


def known_aggregations() -> tuple[str, ...]:
    """The contract's aggregation vocabulary, for the book's tables and
    for tests that assert a plan never invents one."""
    return AGGREGATIONS


__all__ = [
    "BoundRef",
    "CompileError",
    "CompileErrorKind",
    "ExpandedMetric",
    "INTENT_SPEC",
    "Intent",
    "IntentParser",
    "PlanBuilder",
    "compile_intent",
    "expand_calculated_column",
    "expand_metric",
    "known_aggregations",
    "parse_expression",
    "parse_filter",
    "parse_order",
    "render_expression_tree",
    "resolve_joins",
]

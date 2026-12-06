"""The SQL text front end: parsing, shape policy and dialect output.

Contract expressions are SQL, not Python. Parsing them with `ast` used to
require rewriting CASE WHEN into a synthetic function and '=' into '==',
which made the parser's vocabulary the caliber's vocabulary. sqlglot gives
us a real SQL AST and a real dialect layer, so the two concerns separate:
the parser recognises SQL, and the policy decides what a plan may carry.

The policy is deliberately an allowlist of node types and function names.
A node the compiler cannot represent must be refused by name; silently
ignoring it would bind a caliber that computes something else. Widening
the policy is a caller decision, and still does not widen LogicalPlan.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

DEFAULT_DIALECT = "duckdb"

# The caliber vocabulary the current plan can bind. CASE WHEN is a shape
# node here rather than a function, so it needs no entry; COUNT(DISTINCT x)
# is reported as count_distinct to keep the contract's wording stable.
DEFAULT_FUNCTIONS = frozenset(
    {
        "sum",
        "avg",
        "min",
        "max",
        "count",
        "count_distinct",
        "lower",
        "upper",
        "abs",
        "round",
        "coalesce",
    }
)

AGGREGATE_FUNCTIONS = frozenset({"sum", "avg", "min", "max", "count", "count_distinct"})

# Identifier, Literal and friends are an AST's internal scaffolding, not
# grammar the contract author chose; allowing them is what lets a walk
# inspect the expression without special-casing every container.
_STRUCTURAL_NODES: tuple[type[exp.Expression], ...] = (
    exp.Add,
    exp.Sub,
    exp.Mul,
    exp.Div,
    exp.Neg,
    exp.Paren,
    exp.EQ,
    exp.NEQ,
    exp.LT,
    exp.LTE,
    exp.GT,
    exp.GTE,
    exp.And,
    exp.Or,
    exp.Case,
    exp.If,
    exp.Column,
    exp.Identifier,
    exp.Literal,
    exp.Boolean,
    exp.Null,
    exp.Star,
    exp.Distinct,
)


class SqlglotError(Exception):
    """A classified refusal from the text front end. Callers translate it
    into the module's own error type so the rest of the compiler keeps
    branching on `kind` alone."""

    def __init__(self, kind: str, message: str, fix: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.fix = fix


@dataclass(frozen=True)
class ExpressionPolicy:
    """What a plan may carry. `nodes` covers SQL constructs, `functions`
    covers callable names; both are allowlists and both are extensible
    without editing the parser."""

    functions: frozenset[str] = DEFAULT_FUNCTIONS
    nodes: frozenset[type[exp.Expression]] = field(
        default_factory=lambda: frozenset(_STRUCTURAL_NODES)
    )

    def widened(
        self,
        *,
        functions: frozenset[str] = frozenset(),
        nodes: frozenset[type[exp.Expression]] = frozenset(),
    ) -> ExpressionPolicy:
        return ExpressionPolicy(
            functions=self.functions | functions,
            nodes=self.nodes | nodes,
        )


DEFAULT_POLICY = ExpressionPolicy()


def parse(text: str, *, dialect: str = DEFAULT_DIALECT) -> exp.Expression:
    """Parse one SQL expression. A parse failure is classified here so a
    malformed caliber and an unsupported caliber reach the caller under
    the same kind; both mean the compiler must not guess."""
    try:
        tree = sqlglot.parse_one(text, read=dialect)
    except (ParseError, ValueError, TypeError) as exc:
        raise SqlglotError(
            "unsupported_expression",
            f"表达式 {text!r} 无法解析：{exc}",
            "检查括号与 CASE WHEN 的配对；表达式必须是合法的 SQL 片段",
        ) from exc
    if tree is None:
        raise SqlglotError(
            "unsupported_expression",
            f"表达式 {text!r} 为空",
            "指标与计算列表达式必须引用至少一个列",
        )
    return tree


def function_name(node: exp.Func) -> str:
    """COUNT(DISTINCT x) keeps the contract's count_distinct wording.
    Unknown callables arrive as Anonymous, whose name lives in `this`."""
    if isinstance(node, exp.Count) and isinstance(node.args.get("this"), exp.Distinct):
        return "count_distinct"
    if isinstance(node, exp.Anonymous):
        return str(node.name).lower()
    return type(node).sql_name().lower()


def check_shape(
    tree: exp.Expression,
    text: str,
    *,
    policy: ExpressionPolicy = DEFAULT_POLICY,
    allow_bare: bool = False,
) -> None:
    """Reject anything the node/function allowlists do not name. CASE and
    IF are shape nodes, so they are checked as structure rather than as
    callables; every other Func is looked up by SQL name."""

    def reject(why: str) -> None:
        raise SqlglotError(
            "unsupported_expression",
            f"表达式 {text!r} 含不允许的成分：{why}",
            "表达式只支持 模型.列 引用、四则运算、比较与策略允许的函数",
        )

    for node in tree.walk():
        if isinstance(node, exp.Column) and not node.table and not allow_bare:
            reject(f"未限定的列 {node.name!r}（指标表达式要求写成 模型.列）")
        if isinstance(node, exp.Func) and not isinstance(node, (exp.Case, exp.If)):
            name = function_name(node)
            if name not in policy.functions:
                reject(f"函数 {name!r} 不在当前表达式策略内")
            continue
        if type(node) not in policy.nodes:
            reject(f"节点 {type(node).__name__}")


def column_refs(tree: exp.Expression) -> tuple[str, ...]:
    """Model-qualified references in first-visit order. `walk` is stable
    for the same source text, which is all the plan signature needs."""
    result: list[str] = []
    for node in tree.walk():
        if isinstance(node, exp.Column) and node.table:
            text = f"{node.table}.{node.name}"
            if text not in result:
                result.append(text)
    return tuple(result)


def aggregate_calls(tree: exp.Expression) -> tuple[str, ...]:
    return tuple(
        function_name(node)
        for node in tree.walk()
        if isinstance(node, exp.Func)
        and not isinstance(node, (exp.Case, exp.If))
        and function_name(node) in AGGREGATE_FUNCTIONS
    )


def children(node: exp.Expression) -> list[exp.Expression]:
    """Direct children for the tree view. `iter_expressions` skips the
    Identifier scaffolding of a Column, which is a leaf in this view."""
    if isinstance(node, exp.Column):
        return []
    return [
        child for child in node.iter_expressions() if isinstance(child, exp.Expression)
    ]


_BINOP_SYMBOL = {"add": "+", "sub": "-", "mul": "*", "div": "/", "neg": "-"}
_COMPARE_SYMBOL = {
    "eq": "=",
    "neq": "!=",
    "lt": "<",
    "lte": "<=",
    "gt": ">",
    "gte": ">=",
}


def node_label(node: exp.Expression) -> str:
    """A stable, readable label. Operator spelling comes from sqlglot's
    own keys so the label cannot drift from what the node computes."""
    if isinstance(node, exp.Column):
        return f"Ref {node.table}.{node.name}" if node.table else f"Name {node.name}"
    if isinstance(node, exp.Literal):
        return f"Const {node.this!r}"
    if isinstance(node, exp.Boolean):
        return f"Const {str(node.this).lower()!r}"
    if isinstance(node, exp.Null):
        return "Const None"
    if isinstance(node, exp.Star):
        return "Star"
    if isinstance(node, exp.Func) and not isinstance(node, (exp.Case, exp.If)):
        return f"Call {function_name(node)}"
    if isinstance(node, exp.Case):
        return "Case"
    if isinstance(node, exp.If):
        return "When"
    if isinstance(node, (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Neg)):
        return f"BinOp {_BINOP_SYMBOL.get(node.key, node.key)}"
    if isinstance(node, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)):
        return f"Compare {_COMPARE_SYMBOL.get(node.key, node.key)}"
    return type(node).__name__


def canonical(tree: exp.Expression, *, dialect: str = DEFAULT_DIALECT) -> str:
    """One canonical spelling for a caliber. Normalising here keeps the
    same expression from producing two plan signatures just because a
    contract author capitalised a function differently."""
    return tree.sql(dialect=dialect)


def transpile(text: str, target: str, *, source: str = DEFAULT_DIALECT) -> str:
    """Dialect conversion at the text edge. A successful transpile says
    nothing about executability on the target engine; that judgement
    belongs to the output contract downstream."""
    try:
        statements = sqlglot.transpile(text, read=source, write=target)
    except (ParseError, ValueError) as exc:
        raise SqlglotError(
            "transpile_failed",
            f"转译到 {target!r} 失败：{exc}",
            "检查目标方言是否支持该表达式，或改写为规范 SQL 形态",
        ) from exc
    if len(statements) != 1:
        raise SqlglotError(
            "transpile_failed",
            f"转译到 {target!r} 产出 {len(statements)} 条语句",
            "输出契约要求单条语句",
        )
    return statements[0]


def describe_policy(policy: ExpressionPolicy = DEFAULT_POLICY) -> dict[str, Any]:
    """A serialisable view for traces: what the compiler was willing to
    accept on this run."""
    return {
        "functions": sorted(policy.functions),
        "nodes": sorted(node.__name__ for node in policy.nodes),
        "dialect": DEFAULT_DIALECT,
    }

"""Tools under contract: declare, validate, bound, execute, report.

The ch04 form treated a tool as a function that happens to be called by
a model. This module treats it as a protocol between the loop and an
unreliable caller: the spec is the contract (name, description,
input_schema, timeout_s), the registry is the enforcement point, and the
result is an envelope. Bad arguments are rejected at the door with the
parameter's name, the expected type, and how to fix it — the caller is a
model, and a rejection it can read is one it can correct.

run_sql keeps its coarse read-only guard and its connection-interrupt
watchdog; both predate this chapter and both keep their limits stated.
get_schema grew a second face in ch17: the semantic manifest is
the default supply, the old catalog text is the explicit physical view.

ch18 adds compile_query. The same manifest that supplies meaning as
text now backs a tool that consumes it: a structured intent goes in, a
logical plan (or a refusal naming the reason) comes out. The raw
run_sql lane stays registered — expression power still needs an escape
hatch — but the join path is no longer the model's to invent.

ch19 closes the exit. semantic_query takes the same intent, generates a
canonical statement from the plan, runs it through the output contract
and only then executes it. run_sql now passes the same contract before
touching the engine, so the escape hatch is not an unchecked lane.

ch20 puts a gate on the only execution door the tool face exposes. Both
lanes — the generated statement with its blueprint and the raw text
without one — go through guarded_run_sql, which runs the dry-plan five
checks after the output contract and before run_sql. The gate is not a
flag a caller may omit: a registry assembled without a manifest has no
planner, and a registry without a planner refuses to execute anything.
Diagnoses travel back through ToolRejected.details, so the loop can
write one attributable `dry_plan_failed` event without parsing prose.

ch21 consumes those diagnoses rather than adding another gate: the same
ToolRejected.details payload supplies the code and rule the repair loop
classifies. No tool function here is changed by that addition.

ch22 moves authorisation to the planning step. The compiled lanes carry
a trusted SubjectContext bound by the host, never a tool argument; the
subject is resolved before the intent is parsed, and the resulting
LogicalPlan is rewritten by the manifest's policies before any SQL
exists. A refusal is a `policy_denied` result with the rule and the
appeal path attached. The raw run_sql lane is unregistered by default:
a lane with no plan has no place to inject a row predicate, so leaving
it in the model's tool list would be a documented bypass. E8's control
arm opts back in with `allow_raw=True` to reproduce the old shape.

ch23 adds the interaction boundary. A successful semantic_query now
returns a ResultSheet: the same rows the wire text renders, plus one
claim per numeric cell, bound by a GroundingLedger at assembly time.
The wire carries the claim slots, so a model cannot quote a number it
was not shown. A compile refusal of kind ambiguous_path is turned into
an option-shaped clarification request in ToolRejected.details, the
same channel ch22 uses for a policy refusal — both decisions must reach
the user rather than a repair loop. run_sql itself is unchanged: the
raw lane keeps its old text, and the structured form is layered above
it through a shared RowBatch.

ch26 puts the approval gate at the execution boundary, not in the
loop's good intentions. A registry with a gate installed refuses a
sensitive call unless the loop has handed it a one-call grant whose
fingerprint covers the exact arguments. The check happens after
argument validation and before the tool body: a repair loop seeing an
ordinary tool error could rewrite the statement, whereas an
ApprovalRequired exception stops the dispatch and leaves the call
suspended in the log. subset() carries the gate to a child tool face
but never carries a grant, so a subagent cannot inherit an approval.
"""

from __future__ import annotations

import contextlib
import inspect
import re
import threading
import types
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast, get_args, get_origin, get_type_hints

from agentdatum.budget import Budget
from agentdatum.clarify import AmbiguityDetector

# Execution is obtained at assembly time from connectors.get_connector().
# No backend class is imported here, so the tool layer cannot open a
# cursor on its own. The protocol itself is the tool layer's only engine
# vocabulary: every runtime signature takes a Connector, never a driver
# connection.
from agentdatum.connectors.base import Connector
from agentdatum.context import ContextBuilder
from agentdatum.env import ExecutionEnvironment
from agentdatum.governance import (
    ApprovalGate,
    ApprovalGrant,
    ApprovalRequired,
    call_fingerprint,
)
from agentdatum.grounding import GroundingLedger, ResultSheet
from agentdatum.messages import (
    DEFAULT_TIMEOUT_S,
    ToolCall,
    ToolError,
    ToolRejected,
    ToolResult,
    ToolSpec,
    render_error,
)
from agentdatum.semantic.compile import (
    INTENT_SPEC,
    CompileError,
    compile_intent,
)
from agentdatum.semantic.contract import check_output
from agentdatum.semantic.dflane import DualLanePool, SemanticSQLError
from agentdatum.semantic.dryplan import (
    DryPlanner,
    DryPolicy,
    DryReport,
    TableStats,
)
from agentdatum.semantic.graph import GraphError, RelationshipGraph
from agentdatum.semantic.model import Manifest
from agentdatum.semantic.plan import LogicalPlan, render_plan
from agentdatum.semantic.policy import (
    SUBJECT_HINT,
    PolicyOutcome,
    Subject,
    SubjectContext,
    apply_policy,
    denial_for_subject,
)
from agentdatum.semantic.sqlgen import (
    SUPPORTED_DIALECTS,
    SqlgenError,
    generate,
)

if TYPE_CHECKING:
    from agentdatum.model import AgentModel
    from agentdatum.session import SessionStore
    from agentdatum.subagents import SubagentSpawner

ROW_CAP = 100
ROW_CAP_MAX = 1000
QUERY_TIMEOUT_S = 10.0

# Curated, not dumped: real column names, real enum values, the NULL
# corner — structural facts only. This is the PHYSICAL face of the
# catalog. The semantic face (calibers as a manifest) is the default
# supply since ch17; this text is what `physical=true` returns. One
# block per table so slices never re-parse the text.
TABLE_DOCS: dict[str, str] = {
    "customers": """customers(
  cust_id INTEGER 主键, name VARCHAR,
  city VARCHAR 可为 NULL（约 3%）,
  level VARCHAR 取值 bronze/silver/gold,
  created_at TIMESTAMP
)""",
    "orders": """orders(
  order_id INTEGER 主键, cust_id INTEGER → customers.cust_id,
  amt INTEGER, sts VARCHAR, pay_channel VARCHAR, created_at TIMESTAMP
)
  sts 实际取值（大小写混杂）: paid, Paid, PAID, refunded, PENDING, Cancelled
  pay_channel 实际取值（大小写混杂）: alipay, wxpay, Alipay, WXPAY, card""",
    "refunds": """refunds(
  refund_id INTEGER 主键, order_id INTEGER → orders.order_id,
  amt DECIMAL, reason VARCHAR, created_at TIMESTAMP
)""",
    "products": (
        "products(prod_id INTEGER 主键, name VARCHAR, cat VARCHAR, price DECIMAL)"
    ),
    "order_items": """order_items(
  item_id INTEGER 主键, order_id INTEGER → orders.order_id,
  prod_id INTEGER → products.prod_id, qty INTEGER, unit_price DECIMAL
)""",
    "events": (
        "events(cust_id INTEGER → customers.cust_id, event_type VARCHAR, ts TIMESTAMP)"
    ),
}


def semantic_schema_text(manifest: Manifest, tables: list[str] | None = None) -> str:
    """The contract's public face: models with their columns and caliber
    notes, the metric list (the expression IS the caliber), the declared
    relationships, and the verified views. Physical spellings and enum
    counts are deliberately not here — the caller that needs them asks
    for the physical face, and the model that never asks is exactly the
    point: meaning arrives as contract text, not as catalog trivia."""

    names = [m.name for m in manifest.models]
    if tables:
        names = [n for n in names if n in tables]
    lines = [
        f"语义模型 {manifest.name}（{len(manifest.models)} 模型 / "
        f"{len(manifest.metrics)} 指标 / {len(manifest.relationships)} 关系 / "
        f"{len(manifest.views)} 视图）"
    ]
    lines.append("模型（列: 类型 注记；= 开头是计算列）:")
    for model in manifest.models:
        if model.name not in names:
            continue
        cells = []
        for column in model.columns:
            cell = f"{column.name} {column.type}"
            if column.expression is not None:
                cell += f" = {column.expression}"
            if column.note:
                cell += f"（{column.note}）"
            cells.append(cell)
        lines.append(f"{model.name}(" + "; ".join(cells) + ")")
    lines.append("指标（表达式即口径；维度=允许的分组列）:")
    for metric in manifest.metrics:
        head = f"{metric.name} = {metric.expression}"
        tail = f"  聚合={metric.aggregation}"
        if metric.allowed_dimensions:
            tail += "  维度=" + ", ".join(metric.allowed_dimensions)
        lines.append(head + tail)
    if manifest.calibers:
        # 契约的公共面必须包含口径：settled 是已约定的读法（直接采用，
        # 不要重新解读），未 settled 的带默认兜底。口径不渲染，模型就
        # 只能靠列注记的边角料猜约定——那正是 ch23 要消灭的重新解读。
        lines.append("口径（业务约定的读法，直接采用）:")
        for caliber in manifest.calibers:
            readings = " / ".join(f"{o.label}={o.value}" for o in caliber.options)
            if caliber.settled:
                tail = "（已定死）"
            elif caliber.default:
                tail = f"（默认：{caliber.default}）"
            else:
                tail = ""
            note = f"——{caliber.note}" if caliber.note else ""
            lines.append(f"- {caliber.term}: {readings}{tail}{note}")
    if manifest.relationships:
        lines.append("关系:")
        for rel in manifest.relationships:
            keys = ", ".join(
                f"{rel.left}.{k.left} = {rel.right}.{k.right}" for k in rel.join_keys
            )
            lines.append(f"{keys}（{rel.cardinality}）")
    if manifest.views:
        lines.append("视图（已验证查询，可直接引用）:")
        for view in manifest.views:
            lines.append(f"{view.name} → 已验证查询 {view.query_ref}")
    lines.append("以上是语义面；物理目录（枚举实际取值等）用 physical=true 请求。")
    return "\n".join(lines)


def manifest_table_docs(manifest: Manifest) -> dict[str, str]:
    """Physical blocks derived from the contract itself: one block per
    model, columns with declared types and caliber notes. A serving
    deployment binds this instead of the built-in Southwind catalog, so
    the physical face can never describe a different database than the
    contract's models — the mismatch a `physical=true` call would
    otherwise surface as two schemas that do not join."""
    docs: dict[str, str] = {}
    for model in manifest.models:
        cells: list[str] = []
        for col in model.columns:
            cell = f"{col.name} {col.type}"
            if col.note:
                cell += f"（{col.note}）"
            cells.append(cell)
        docs[model.name] = model.name + "(\n  " + ",\n  ".join(cells) + "\n)"
    return docs


def physical_schema_text(
    tables: list[str] | None = None,
    *,
    table_docs: dict[str, str] | None = None,
) -> str:
    """The pre-contract face: curated structural blocks. With `tables`,
    return only those blocks (and only existing ones — a typo in a table
    name selects nothing, which is the honest failure for a name the
    catalog does not know). `table_docs` swaps in a caller-built catalog
    (same block-per-table shape) so a non-Southwind database can present
    its own physical face without re-curating the constant."""
    docs = TABLE_DOCS if table_docs is None else table_docs
    if not tables:
        return "\n".join(docs.values())
    return "\n".join(docs[t] for t in tables if t in docs)


def get_schema(
    tables: list[str] | None = None,
    physical: bool = False,
    *,
    manifest: Manifest | None = None,
    table_docs: dict[str, str] | None = None,
) -> str:
    """Two faces over one catalog. Default is the semantic face rendered
    from the manifest (models, calibers, metrics, relationships);
    `physical=true` returns the raw catalog blocks instead. A manifest
    is bound by the registry at assembly time — a bare call without one
    falls back to the physical face rather than inventing a contract.

    The model does the choosing; this function only honors it."""
    if physical or manifest is None:
        return physical_schema_text(tables, table_docs=table_docs)
    return semantic_schema_text(manifest, tables)


def search_models(
    question: str,
    k: int = 5,
    *,
    manifest: Manifest | None = None,
    builder: ContextBuilder | None = None,
) -> str:
    """Schema linking as a tool. The brief injection picks the model's
    first read; this covers everything the first read missed — a
    follow-up that drifted to another topic, a contract too large for
    any budget. The question is scored against the SAME index the
    brief used (one builder, one retriever, no second copy), and the
    reply is names plus one coverage line each, never full schema
    text: at hundreds of models the tool's own answer must stay a
    pointer, with get_schema(tables=[...]) doing the re-ingestion."""
    if builder is None:
        raise ToolRejected(
            "没有装配检索索引，无法按问题检索模型",
            "在装配阶段把 ContextBuilder 绑定到注册表（assemble_bundle 已默认绑定）",
        )
    if manifest is None:
        raise ToolRejected(
            "没有装配语义契约，无法渲染模型摘要",
            "在装配阶段把 assemble_manifest 的结果绑定到注册表",
        )
    names = builder.rank(question, k=k)
    if not names:
        # The honest miss: name every model, so the caller can still
        # pick by name instead of guessing in the dark. Names only —
        # a few hundred of them is a list, not a dump.
        return "没有命中相关模型。契约的全部模型：" + ", ".join(
            m.name for m in manifest.models
        )
    lines = []
    for name in names:
        model = next(m for m in manifest.models if m.name == name)
        cells = [f"{c.name}（{c.note}）" if c.note else c.name for c in model.columns]
        line = f"{name}（{'; '.join(cells)}）"
        metrics = [
            metric.name
            for metric in manifest.metrics
            if f"{name}." in metric.expression
        ]
        if metrics:
            line += f"；相关指标：{', '.join(metrics)}"
        lines.append(line)
    lines.append(
        "以上按相关性排序；对选定的模型用 get_schema(tables=[...]) 取完整口径。"
    )
    return "\n".join(lines)


def require_subject(subjects: SubjectContext | None) -> Subject:
    """Resolve who is asking before the intent is parsed. A missing
    subject is not an anonymous, least-privileged identity: it is no
    identity at all, and no policy can be honestly evaluated for it."""
    if subjects is None or not subjects.bound:
        denial = denial_for_subject(None)
        raise ToolRejected(
            denial.render(),
            SUBJECT_HINT,
            details={
                "event": "policy_denied",
                "payload": PolicyOutcome(
                    None, (), (denial,), "(anonymous)"
                ).event_payload(),
            },
        )
    return subjects.current


def policy_gate(
    plan: LogicalPlan, subject: Subject, manifest: Manifest
) -> PolicyOutcome:
    """The one place a plan is rewritten for its subject. Refusals carry
    the whole outcome in ToolRejected.details, so the loop can write an
    attributable event without reading the model-facing message."""
    outcome = apply_policy(plan, subject, manifest)
    if not outcome.ok or outcome.plan is None:
        raise ToolRejected(
            "\n".join(denial.render() for denial in outcome.denials),
            SUBJECT_HINT,
            details={"event": "policy_denied", "payload": outcome.event_payload()},
        )
    return outcome


def _compile_refusal(manifest: Manifest, exc: CompileError) -> ToolRejected:
    """An ambiguous join is a question for the user, not an error for the
    repair loop. ch21 would classify a `rejected` result as semantic and
    inject a rewrite hint; rewriting cannot choose between two equally
    short paths, so the refusal carries the option-shaped request in
    log-only details and the loop stops to ask."""
    request = AmbiguityDetector(manifest).from_compile_error(exc)
    if request is not None:
        return ToolRejected(
            request.render(),
            exc.hint,
            details={
                "event": "clarification_required",
                "payload": request.event_payload(),
            },
        )
    detail = "\n".join(exc.details)
    message = exc.message + (f"\n{detail}" if detail else "")
    return ToolRejected(message, exc.hint)


def compile_query(
    metrics: list[str],
    dimensions: list[str] | None = None,
    filters: list[str] | None = None,
    order_by: list[str] | None = None,
    limit: int | None = None,
    *,
    manifest: Manifest | None = None,
    graph: RelationshipGraph | None = None,
    subjects: SubjectContext | None = None,
) -> str:
    """Compile an intent into a plan, or refuse with a readable cause.

    The parameters mirror INTENT_SPEC's properties exactly, because the
    registry calls this with `fn(**args)` after the ch07 validator has
    checked them. Reassembling the payload here is what lets the same
    `compile_intent` serve both a tool call and a direct programmatic
    call without two implementations of the contract.

    A path with two equally short solutions is not an error to swallow:
    it is surfaced as `rejected` with both candidates, so the caller can
    disambiguate instead of receiving a plan built on a coin flip.
    """
    if manifest is None:
        raise ToolRejected(
            "没有装配语义契约，无法编译意图",
            "在装配阶段把 assemble_manifest 的结果绑定到注册表",
        )
    subject = require_subject(subjects)
    payload: dict = {"metrics": metrics}
    if dimensions is not None:
        payload["dimensions"] = dimensions
    if filters is not None:
        payload["filters"] = filters
    if order_by is not None:
        payload["order_by"] = order_by
    if limit is not None:
        payload["limit"] = limit
    try:
        plan = compile_intent(manifest, payload, graph=graph)
    except CompileError as exc:
        raise _compile_refusal(manifest, exc) from exc
    except GraphError as exc:
        raise ToolRejected(exc.message, exc.hint) from exc
    outcome = policy_gate(plan, subject, manifest)
    assert outcome.plan is not None  # policy_gate refuses every other shape
    return render_plan(outcome.plan) + "\n" + outcome.render()


SEMANTIC_QUERY_SPEC = ToolSpec(
    name="semantic_query",
    prompt_summary="提交结构化意图生成并执行规范 SQL",
    description=(
        "把结构化意图编译成逻辑计划，生成规范 SQL，"
        "过输出契约三关与 dry-plan 五检后执行并返回结果集。"
        "dialect 只影响展示的目标方言文本，本地执行始终用规范 SQL。"
    ),
    input_schema={
        "type": "object",
        "properties": {
            "metrics": {"type": "array", "items": {"type": "string"}},
            "dimensions": {"type": "array", "items": {"type": "string"}},
            "filters": {"type": "array", "items": {"type": "string"}},
            "order_by": {"type": "array", "items": {"type": "string"}},
            "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
            "dialect": {"type": "string", "enum": list(SUPPORTED_DIALECTS)},
        },
        "required": ["metrics"],
    },
)


def semantic_query(
    metrics: list[str],
    dimensions: list[str] | None = None,
    filters: list[str] | None = None,
    order_by: list[str] | None = None,
    limit: int | None = None,
    dialect: str = "duckdb",
    *,
    manifest: Manifest | None = None,
    graph: RelationshipGraph | None = None,
    connector: Connector | None = None,
    planner: DryPlanner | None = None,
    subjects: SubjectContext | None = None,
    ledger: GroundingLedger | None = None,
) -> str:
    """Intent in, checked result set out. The generated statement is the
    only thing executed: a target-dialect rendering is a display artifact
    until its engine has been connected and validated. The rows and the
    claim slots in the reply come from ONE RowBatch, so the numbers the
    model reads are the numbers the answer verifier will accept."""
    if manifest is None or connector is None:
        raise ToolRejected(
            "没有装配语义契约或数据库连接，无法生成并执行查询",
            "在装配阶段把 assemble_manifest 的结果与连接绑定到注册表",
        )
    subject = require_subject(subjects)
    payload: dict = {"metrics": metrics}
    for key, value in (
        ("dimensions", dimensions),
        ("filters", filters),
        ("order_by", order_by),
        ("limit", limit),
    ):
        if value is not None:
            payload[key] = value
    try:
        plan = compile_intent(manifest, payload, graph=graph)
        outcome = policy_gate(plan, subject, manifest)
        assert outcome.plan is not None
        generated = generate(outcome.plan, manifest, dialect=dialect)
    except CompileError as exc:
        raise _compile_refusal(manifest, exc) from exc
    except GraphError as exc:
        raise ToolRejected(exc.message, exc.hint) from exc
    except SqlgenError as exc:
        raise ToolRejected(exc.message, exc.hint) from exc

    report = check_output(
        generated.canonical, manifest, outcome.plan, connector=connector
    )
    if not report.ok:
        violation = report.violations[0]
        raise ToolRejected(violation.message, violation.hint)
    batch, dry = guarded_rows(
        connector,
        generated.canonical,
        planner=planner,
        plan=outcome.plan,
    )
    sheet = ResultSheet.from_rows(
        generated.canonical,
        batch.rows,
        batch.columns,
        truncated=batch.truncated,
        slot_offset=ledger.next_offset() if ledger is not None else 0,
    )
    if ledger is not None:
        ledger.record(sheet)
    lines = [f"canonical SQL: {generated.canonical}"]
    if generated.transpiled:
        lines.append(f"{generated.dialect} SQL (display only): {generated.sql}")
    lines.append(outcome.render().splitlines()[0])
    lines.append(report.render())
    lines.append(dry.render())
    lines.append(
        sheet.render(
            include_claims=ledger.claim_slots_enabled if ledger is not None else True
        )
    )
    return "\n".join(lines)


SEMANTIC_SQL_SPEC = ToolSpec(
    name="semantic_sql_query",
    prompt_summary="在契约视图上执行只读 SELECT",
    description=(
        "执行一条引用契约模型名的只读 SELECT：可含 CTE、窗口函数、集合运算与多个聚合。"
        "表名只能是 get_schema 给出的模型名；列必须写成 模型.列 或 CTE别名.列。"
        "主体策略已写进会话视图，物理表不可寻址。"
    ),
    input_schema={
        "type": "object",
        "properties": {"sql": {"type": "string"}},
        "required": ["sql"],
    },
)


def semantic_sql_query(
    sql: str,
    *,
    manifest: Manifest | None = None,
    subjects: SubjectContext | None = None,
    ledger: GroundingLedger | None = None,
    pool: DualLanePool | None = None,
    row_cap: int = ROW_CAP,
) -> str:
    """The complex-query lane's tool face. It runs the same ResultSheet
    and GroundingLedger path as semantic_query, so a number quoted from
    a window query is held to the same answer boundary as one from an
    intent. Its checks are not the dry-plan five: those inspect the
    statement before execution, while this one is bound against a
    DataFusion catalog whose only tables are policy-derived views, then
    unparsed to SQL and run by the same `Connector` the intent lane
    uses — both obtained from `get_connector()`."""
    if manifest is None or pool is None:
        raise ToolRejected(
            "没有装配语义契约或双通路会话，无法绑定语义 SQL",
            "在装配阶段把 manifest 与 DualLanePool 绑定到注册表",
        )
    subject = require_subject(subjects)
    try:
        lane = pool.session(subject)
        bound = lane.compile(sql)
    except SemanticSQLError as exc:
        raise ToolRejected(
            exc.message,
            exc.hint,
            details={
                "event": "semantic_sql_rejected",
                "payload": {
                    "kind": exc.kind,
                    "message": exc.message,
                    "hint": exc.hint,
                    "subject": subject.name,
                    "denial": (
                        exc.denial.to_dict() if exc.denial is not None else None
                    ),
                },
            },
        ) from exc
    batch = lane.execute(bound, row_cap=row_cap)
    sheet = ResultSheet.from_rows(
        bound.sql,
        batch.rows,
        batch.columns,
        truncated=batch.truncated,
        slot_offset=ledger.next_offset() if ledger is not None else 0,
    )
    if ledger is not None:
        ledger.record(sheet)
    return "\n".join(
        (
            f"semantic SQL: {bound.sql}",
            bound.render(),
            lane.render().splitlines()[0],
            f"plan signature: {bound.plan_signature}",
            sheet.render(
                include_claims=(
                    ledger.claim_slots_enabled if ledger is not None else True
                )
            ),
        )
    )


def guarded_rows(
    connector: Connector,
    sql: str,
    *,
    planner: DryPlanner | None,
    plan: LogicalPlan | None = None,
    row_cap: int = ROW_CAP,
    timeout_s: float = QUERY_TIMEOUT_S,
) -> tuple[RowBatch, DryReport]:
    """The only execution door the tool face exposes. The output contract
    ran upstream; this is the second and last check before the engine.
    run_sql stays a primitive with no gate of its own — wiring it into a
    registry without this function would remove the guarantee, which is
    why every factory below binds the same planner to both lanes.

    A refusal carries the whole report in ToolRejected.details. The loop
    turns it into a `dry_plan_failed` event; the model sees message and
    hint through the ordinary wire error, never the structured payload."""
    if planner is None:
        raise ToolRejected(
            "没有装配 dry-plan 检查，拒绝执行任何语句",
            "在装配阶段把 manifest、策略与行数快照绑定到注册表",
        )
    report = planner.check(sql, plan)
    if not report.ok:
        diagnosis = report.diagnoses[0]
        raise ToolRejected(
            diagnosis.message,
            diagnosis.hint,
            details={"event": "dry_plan_failed", "payload": report.event_payload()},
        )
    batch = run_rows(connector, sql, row_cap=row_cap, timeout_s=timeout_s)
    return batch, report


def guarded_run_sql(
    connector: Connector,
    sql: str,
    *,
    planner: DryPlanner | None,
    plan: LogicalPlan | None = None,
    row_cap: int = ROW_CAP,
    timeout_s: float = QUERY_TIMEOUT_S,
    ledger: GroundingLedger | None = None,
) -> tuple[str, DryReport]:
    """The text form used by the raw lane. It goes through the same gate
    as guarded_rows and renders the same batch, so the two lanes cannot
    disagree about what was executed. With a ledger attached, the very
    same batch also produces the claim slots: a raw SELECT is not a hole
    in the answer boundary."""
    batch, report = guarded_rows(
        connector,
        sql,
        planner=planner,
        plan=plan,
        row_cap=row_cap,
        timeout_s=timeout_s,
    )
    text = _render_batch(batch, row_cap)
    if ledger is not None:
        sheet = ResultSheet.from_rows(
            sql,
            batch.rows,
            batch.columns,
            truncated=batch.truncated,
            slot_offset=ledger.next_offset(),
        )
        ledger.record(sheet)
        if ledger.claim_slots_enabled:
            text += "\n" + sheet.render_claims()
    return text, report


def checked_run_sql(
    sql: str,
    connector: Connector,
    manifest: Manifest | None,
    *,
    planner: DryPlanner | None = None,
    row_cap: int = ROW_CAP,
    timeout_s: float = QUERY_TIMEOUT_S,
    ledger: GroundingLedger | None = None,
) -> str:
    """The raw lane keeps its coarse read-only gate and the output
    contract, then passes the same dry-plan gate as the compiled lane.
    Without a blueprint `plan_equivalent` is reported as not applicable,
    not faked; dry-plan's reference check says the same in its detail."""
    if manifest is not None:
        report = check_output(sql, manifest, None, connector=connector)
        if not report.ok:
            violation = report.violations[0]
            raise ToolRejected(violation.message, violation.hint)
    rows, _ = guarded_run_sql(
        connector,
        sql,
        planner=planner,
        row_cap=row_cap,
        timeout_s=timeout_s,
        ledger=ledger,
    )
    return rows


def make_planner(
    connector: Connector,
    manifest: Manifest | None,
    graph: RelationshipGraph | None,
    *,
    policy: DryPolicy | None = None,
    stats: TableStats | None = None,
) -> DryPlanner | None:
    """Assembly-time wiring. The row-count snapshot is collected once
    here, not on every check: dry-plan itself issues no business query,
    and a snapshot that ages is exactly why cost is advisory."""
    if manifest is None or graph is None:
        return None
    tables = tuple(model.table_reference for model in manifest.models)
    return DryPlanner(
        manifest,
        policy or DryPolicy.for_manifest(manifest),
        stats or TableStats.from_connector(connector, tables),
        graph,
        connector,
    )


class GuardError(Exception):
    pass


class ToolTimeoutError(Exception):
    """The call outlived its time budget — raised by a tool's own
    watchdog (run_sql interrupts the connection) or by the registry's
    backstop (which can only abandon, never kill)."""


def assert_readonly(sql: str) -> None:
    """Coarse read-only gate: SELECT/WITH only, single statement."""
    if ";" in sql:
        raise GuardError("multiple statements are not allowed (found ';')")
    if not re.match(r"^\s*(select|with)\b", sql, flags=re.IGNORECASE):
        raise GuardError("only SELECT/WITH queries are allowed")


# A single-threaded caller has no one to interleave with; nullcontext
# keeps run_sql's body one shape for both callers.
_UNGUARDED = contextlib.nullcontext()


@dataclass(frozen=True)
class RowBatch:
    """One execution's rows, column names and truncation flag. The text
    lane and the grounding lane both render from this object; two reads
    of the same statement would let a claim describe a different result
    set than the one the model saw."""

    rows: tuple[tuple[object, ...], ...]
    columns: tuple[str, ...]
    truncated: bool


def run_rows(
    connector: Connector,
    sql: str,
    *,
    row_cap: int = ROW_CAP,
    timeout_s: float = QUERY_TIMEOUT_S,
    guard: object = None,
) -> RowBatch:
    """The structured form of run_sql. The read-only gate stays here;
    the engine-facing execution is the `Connector` the caller assembled —
    one execution exit, so the two lanes cannot drift into two execution
    implementations. `timeout_s` rides on the call: an engine with an
    interrupt path honors the override, one without ignores it."""
    from agentdatum.connectors import ConnectorError

    assert_readonly(sql)
    try:
        result = connector.execute(sql, row_cap=row_cap, timeout_s=timeout_s)
    except ConnectorError as exc:
        if exc.kind == "timeout":
            raise ToolTimeoutError(exc.message) from exc
        raise
    return RowBatch(result.rows, result.columns, result.truncated)


def _render_batch(batch: RowBatch, row_cap: int) -> str:
    body = "\n".join(repr(row) for row in batch.rows)
    note = f"\n(... truncated at {row_cap} rows)" if batch.truncated else ""
    return f"{len(batch.rows)} row(s):\n{body}{note}"


def run_sql(
    connector: Connector,
    sql: str,
    *,
    row_cap: int = ROW_CAP,
    timeout_s: float = QUERY_TIMEOUT_S,
    guard: object = None,
) -> str:
    assert_readonly(sql)
    # One connection serves one query at a time. execute() and
    # fetchmany() are two calls, and two threads interleaving them on a
    # shared connection eat each other's result sets — the subagent
    # fan-out of ch13 made this observable as empty replies. The lock
    # spans the whole execute/fetch window; the timer starts after the
    # lock is granted, so a query's timeout measures its own execution,
    # never the sibling's. The registry-level backstop can still abandon
    # a worker without killing it, but this watchdog interrupts the
    # connection first, and the interrupted worker releases the lock.
    # (guard is typed `object` so get_type_hints can evaluate the
    # annotation; threading.Lock is a factory, not a type.)
    return _render_batch(
        run_rows(connector, sql, row_cap=row_cap, timeout_s=timeout_s, guard=guard),
        row_cap,
    )


# ---------------------------------------------------------------------------
# The validator: JSON Schema's smallest honest subset
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Violation:
    """One way the args break the contract, written to be acted on:
    the path, what is wrong, and the fix. Paths use schema vocabulary
    (sql, row_cap, tables[0]) so the caller can aim its correction."""

    path: str
    problem: str
    retry_hint: str


def json_type_name(value: object) -> str:
    """The JSON name for a Python value's type. bool is tested before
    int because bool is an int subclass — the same trap the type checks
    below must not fall into."""
    match value:
        case bool():
            return "boolean"
        case str():
            return "string"
        case int():
            return "integer"
        case float():
            return "number"
        case dict():
            return "object"
        case list():
            return "array"
        case None:
            return "null"
    return type(value).__name__


def _matches_type(value: object, expected: str) -> bool:
    if expected == "integer":
        # row_cap=True would pass isinstance(value, int) and silently
        # fetch True + 1 rows; bool must fail integer, always.
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    checks: dict[str, Callable[[object], bool]] = {
        "string": lambda v: isinstance(v, str),
        "boolean": lambda v: isinstance(v, bool),
        "array": lambda v: isinstance(v, list),
        "object": lambda v: isinstance(v, dict),
        "null": lambda v: v is None,
    }
    check = checks.get(expected)
    return check(value) if check else True


def _validate_value(path: str, value: object, subschema: dict) -> list[Violation]:
    violations: list[Violation] = []
    expected_type = subschema.get("type")
    if expected_type is not None and not _matches_type(value, expected_type):
        violations.append(
            Violation(
                path,
                f"参数 `{path}` 需要 {expected_type}，收到 {json_type_name(value)}",
                f"把 `{path}` 作为 {expected_type} 传入",
            )
        )
        return violations  # bounds and enums assume the type held
    if "enum" in subschema and value not in subschema["enum"]:
        allowed = "、".join(repr(v) for v in subschema["enum"])
        violations.append(
            Violation(
                path,
                f"参数 `{path}` 的取值 {value!r} 不在枚举内",
                f"从这些取值中选择：{allowed}",
            )
        )
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in subschema and value < subschema["minimum"]:
            violations.append(
                Violation(
                    path,
                    f"参数 `{path}` 为 {value}，低于最小值 {subschema['minimum']}",
                    f"把 `{path}` 提高到至少 {subschema['minimum']}",
                )
            )
        if "maximum" in subschema and value > subschema["maximum"]:
            violations.append(
                Violation(
                    path,
                    f"参数 `{path}` 为 {value}，超过最大值 {subschema['maximum']}",
                    f"把 `{path}` 降低到最多 {subschema['maximum']}",
                )
            )
    if isinstance(value, list) and "items" in subschema:
        for i, item in enumerate(value):
            violations.extend(_validate_value(f"{path}[{i}]", item, subschema["items"]))
    return violations


def validate_args(spec: ToolSpec, args: object) -> list[Violation]:
    """Check args against spec.input_schema.

    The subset is type / required / enum / minimum / maximum, plus item
    checks for arrays — every keyword this book uses, and no more.
    Undeclared parameters are violations: JSON Schema would allow them
    by default, but the caller is a model, and a typo'd parameter name
    (query instead of sql) needs the rejection that names it.
    """
    if not isinstance(args, dict):
        return [
            Violation(
                "(root)",
                f"参数整体需要 object，收到 {json_type_name(args)}",
                '以对象形式传参，例如 {"sql": "SELECT 1"}',
            )
        ]
    schema = spec.input_schema
    properties: dict = schema.get("properties", {})
    required: list = schema.get("required", [])
    declared = "、".join(f"`{name}`" for name in properties)
    violations: list[Violation] = []
    for name in args:
        if name not in properties:
            violations.append(
                Violation(
                    str(name),
                    f"未声明的参数 `{name}`",
                    f"声明的参数：{declared or '（无）'}",
                )
            )
    for name, subschema in properties.items():
        if name not in args:
            if name in required:
                violations.append(
                    Violation(
                        name,
                        f"缺少必需参数 `{name}`",
                        f"补上 `{name}` 参数",
                    )
                )
            continue
        violations.extend(_validate_value(name, args[name], subschema))
    return violations


# ---------------------------------------------------------------------------
# Growing a schema from a signature
# ---------------------------------------------------------------------------

_PRIMITIVE: dict[object, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
}


def _property_for(annotation: object) -> dict | None:
    """One property sketch from one annotation; None if not model-facing.

    In a union with None, the None member means "may be omitted" — which
    the signature's default already says. Only the surviving type is
    declared: an explicit null is a type violation, not an omission.
    """
    if isinstance(annotation, types.UnionType):
        members = [a for a in get_args(annotation) if a is not type(None)]
        if len(members) != 1:
            return None
        annotation = members[0]
    if annotation in _PRIMITIVE:
        return {"type": _PRIMITIVE[annotation]}
    if get_origin(annotation) is list:
        (item,) = get_args(annotation) or (str,)
        return {"type": "array", "items": {"type": _PRIMITIVE.get(item, "string")}}
    return None


def schema_from_hints(
    fn: Callable,
    *,
    skip: frozenset[str] = frozenset(),
    descriptions: dict[str, dict] | None = None,
    constraints: dict[str, dict] | None = None,
) -> dict:
    """Grow an input schema from a function's own annotations.

    The generated half (types, required) cannot drift from the signature
    Python actually binds; descriptions and bounds stay hand-written
    because only a person knows what the values mean. The contract
    grows out of the function instead of being copied beside it in a
    second dict nobody updates.
    """
    descriptions = descriptions or {}
    constraints = constraints or {}
    hints = get_type_hints(fn)
    properties: dict[str, dict] = {}
    required: list[str] = []
    for name, param in inspect.signature(fn).parameters.items():
        if name in skip:
            continue
        prop = _property_for(hints.get(name))
        if prop is None:
            continue
        prop.update(descriptions.get(name, {}))
        prop.update(constraints.get(name, {}))
        properties[name] = prop
        if param.default is inspect.Parameter.empty:
            required.append(name)
    return {"type": "object", "properties": properties, "required": required}


# ---------------------------------------------------------------------------
# The built-in tools' contracts
# ---------------------------------------------------------------------------

GET_SCHEMA_SPEC = ToolSpec(
    name="get_schema",
    prompt_summary="返回语义模型的口径与列注记",
    description=(
        "返回语义模型面：模型与列的口径注记、指标清单（表达式即口径）、"
        "已声明的关系与视图。tables 参数可选：只要指定模型；"
        "physical=true 改返物理目录（列类型与枚举实际取值）。"
        "写查询前先调用它。"
    ),
    input_schema=schema_from_hints(
        get_schema,
        skip=frozenset({"manifest"}),
        descriptions={
            "tables": {"description": "只要这些模型；省略则返回全部"},
            "physical": {"description": "true 时返回物理目录而不是语义模型面"},
        },
    ),
)

SEARCH_MODELS_SPEC = ToolSpec(
    name="search_models",
    prompt_summary="按问题检索相关契约模型",
    description=(
        "按问题文本检索语义模型，返回最相关的 k 个模型（名称+列摘要+相关指标）。"
        "契约模型很多、当前上下文没有相关模型时，先用它定位，"
        "再用 get_schema(tables=[...]) 取选定模型的完整口径。"
    ),
    input_schema=schema_from_hints(
        search_models,
        skip=frozenset({"manifest", "builder"}),
        descriptions={
            "question": {"description": "当前问题或话题"},
            "k": {"description": "返回模型数上限"},
        },
        constraints={"k": {"minimum": 1, "maximum": 20}},
    ),
)

RUN_SQL_SPEC = ToolSpec(
    name="run_sql",
    prompt_summary="在数据库上执行只读 SELECT",
    description=(
        "在数据库上执行一条只读查询（SELECT/WITH），"
        f"返回至多 row_cap 行（默认 {ROW_CAP}、上限 {ROW_CAP_MAX}）；"
        f"超时由 timeout_s 控制（默认 {QUERY_TIMEOUT_S}s、上限 {DEFAULT_TIMEOUT_S}s）。"
    ),
    input_schema=schema_from_hints(
        run_sql,
        skip=frozenset({"connector", "guard"}),
        descriptions={
            "sql": {"description": "要执行的查询 SQL，单条 SELECT/WITH 语句"},
            "row_cap": {"description": "返回行数上限"},
            "timeout_s": {"description": "查询超时秒数"},
        },
        constraints={
            "row_cap": {"minimum": 1, "maximum": ROW_CAP_MAX},
            "timeout_s": {"minimum": 0.1, "maximum": DEFAULT_TIMEOUT_S},
        },
    ),
    timeout_s=DEFAULT_TIMEOUT_S,
)


# ---------------------------------------------------------------------------
# The registry: the pipeline and its envelope
# ---------------------------------------------------------------------------

TIMEOUT_HINT = (
    "缩小扫描范围或加过滤条件后重试；"
    f"确需更久可调大 timeout_s（上限 {DEFAULT_TIMEOUT_S}s）"
)


class ToolRegistry:
    """Register tools by spec; run calls through the contract pipeline.

    Five stages, five failure kinds, one envelope: lookup
    (unknown_tool), validation (invalid_args), the tool's own semantic
    refusal (rejected), the time budget (timeout), execution
    (exec_error). Everything a stage rejects is a reported result, not
    an exception — the loop feeds it back and the caller gets its
    chance to correct. Exceptions escape only when the pipeline itself
    is broken; classifying those remains the loop's job, unchanged
    from the previous chapter.

    A tool discovered over a protocol enters through the same register
    call and the same five stages. Provenance is recorded beside it so
    a trace can say which side of the boundary a call came from; it is
    not a permission — the permission gate lives at the call site.
    """

    def __init__(self) -> None:
        self._tools: dict[str, tuple[ToolSpec, Callable]] = {}
        self._sources: dict[str, str] = {}
        self._gate: ApprovalGate | None = None
        self._grants: dict[str, ApprovalGrant] = {}

    @property
    def gate(self) -> ApprovalGate | None:
        """Read-only view of the installed boundary check. ch29's
        tool-face composition test compares identity: a child registry
        must share the parent's gate, not a second instance that could
        hold different permits."""
        return self._gate

    def install_gate(self, gate: ApprovalGate) -> None:
        """Arm the execution boundary. Without this call the registry
        behaves exactly as ch25 did, which is what keeps the earlier
        chapters' trajectories byte-for-byte reproducible."""
        self._gate = gate

    def grant(self, permit: ApprovalGrant) -> None:
        """Hand over one permit for one call id.

        The permit is consumed on the next invoke and is checked against
        the call's argument fingerprint, so a grant cannot be replayed
        against a different statement.
        """
        self._grants[permit.call_id] = permit

    def register(
        self, spec: ToolSpec, fn: Callable, *, source: str = "builtin"
    ) -> None:
        self._tools[spec.name] = (spec, fn)
        self._sources[spec.name] = source

    def register_external(self, spec: ToolSpec, fn: Callable, *, source: str) -> None:
        self.register(spec, fn, source=source)

    def specs(self) -> list[ToolSpec]:
        return [spec for spec, _ in self._tools.values()]

    def sources(self) -> dict[str, str]:
        return dict(self._sources)

    def unmount(self, source: str) -> tuple[str, ...]:
        """Remove every tool from one external server, and only those."""
        names = tuple(
            name for name, origin in self._sources.items() if origin == source
        )
        for name in names:
            del self._tools[name]
            del self._sources[name]
        return names

    def subset(self, names: tuple[str, ...]) -> ToolRegistry:
        """A child registry holding only the named tools.

        A subagent's face is its tool list: an explorer that only reads
        gets the reading tools, and nothing else exists to call. The
        same contract pipeline runs inside; what changes is the surface
        it polices.
        """
        child = ToolRegistry()
        if self._gate is not None:
            child.install_gate(self._gate)
        for name in names:
            entry = self._tools.get(name)
            if entry is None:
                raise KeyError(f"no tool named {name!r} to subset")
            child.register(
                entry[0], entry[1], source=self._sources.get(name, "builtin")
            )
        return child

    def invoke(self, call: ToolCall) -> ToolResult:
        entry = self._tools.get(call.name)
        if entry is None:
            return self._fail(
                call.id,
                ToolError(
                    "unknown_tool",
                    f"没有名为 {call.name!r} 的工具",
                    f"可用工具：{'、'.join(sorted(self._tools))}",
                ),
            )
        spec, fn = entry
        violations = validate_args(spec, call.args)
        if violations:
            message = "；".join(v.problem for v in violations)
            hint = "；".join(dict.fromkeys(v.retry_hint for v in violations))
            return self._fail(call.id, ToolError("invalid_args", message, hint))
        if self._gate is not None and self._gate.requires(call) is not None:
            # The grant is consumed here, before any tool body runs. A
            # call that reaches this line without one — a direct invoke,
            # a subagent's subset, a replayed id — never executes.
            permit = self._grants.pop(call.id, None)
            if permit is None or permit.fingerprint != call_fingerprint(call):
                raise ApprovalRequired(
                    "sensitive call has no matching approval grant",
                    ticket_id=permit.ticket_id if permit else "",
                )
        try:
            output = self._run_bounded(spec, fn, call.args)
        except ToolRejected as exc:
            return self._fail(call.id, exc.error)
        except ToolTimeoutError as exc:
            return self._fail(call.id, ToolError("timeout", str(exc), TIMEOUT_HINT))
        except GuardError as exc:
            return self._fail(
                call.id,
                ToolError(
                    "exec_error",
                    f"被只读守卫拒绝：{exc}",
                    "只执行单条 SELECT/WITH 查询",
                ),
            )
        except Exception as exc:  # duckdb raises many error types
            return self._fail(
                call.id,
                ToolError(
                    "exec_error",
                    str(exc).splitlines()[0][:200],
                    "参数已通过校验；这是执行期错误，检查查询内容后重试",
                ),
            )
        return ToolResult(
            call.id, True, output if isinstance(output, str) else repr(output)
        )

    def _run_bounded(self, spec: ToolSpec, fn: Callable, args: dict) -> object:
        """Hold a call to spec.timeout_s.

        Python threads cannot be killed, so this backstop can only stop
        waiting and report — the thread runs on. Tools with a real
        interrupt (run_sql interrupts the connection) fire their own
        watchdog first and the work actually stops; the backstop exists
        for tools that would otherwise hang the loop forever.
        """
        box: list[tuple[str, object]] = []

        def run() -> None:
            try:
                box.append(("ok", fn(**args)))
            except Exception as exc:  # delivered to the caller below
                box.append(("err", exc))

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(spec.timeout_s)
        if not box:
            raise ToolTimeoutError(
                f"{spec.name} 超过 {spec.timeout_s}s 未返回，已放弃等待"
            )
        status, payload = box[0]
        if status == "err":
            assert isinstance(payload, BaseException)
            raise payload
        return payload

    @staticmethod
    def _fail(call_id: str, error: ToolError) -> ToolResult:
        return ToolResult(call_id, False, render_error(error), error)


def default_registry(
    connector: Connector,
    *,
    manifest: Manifest | None = None,
    dry_policy: DryPolicy | None = None,
    table_stats: TableStats | None = None,
    subjects: SubjectContext | None = None,
    ledger: GroundingLedger | None = None,
    allow_raw: bool = False,
    gate: ApprovalGate | None = None,
    table_docs: dict[str, str] | None = None,
    query_timeout_s: float = QUERY_TIMEOUT_S,
    builder: ContextBuilder | None = None,
) -> ToolRegistry:
    """Tools over a connection the caller owns — the in-memory loader
    or any writable handle. The regex gate is the only read-only
    enforcement here; this is the form the earlier chapters shipped.
    One lock per registry: fan-out subs share the connection, so they
    also share the turn to use it.

    A manifest, when passed, is bound into get_schema at this moment —
    the same wiring pattern run_sql's connection uses. The caller is
    expected to have gone through assemble_manifest first; binding here
    is wiring, not validation. The relationship graph is built once
    here too: it is immutable, and a self-loop or parallel edges in the
    contract fail at assembly rather than on the first tool call.

    The same assembly binds the dry-plan gate. Both execution tools get
    the identical planner instance, so a policy or a row-count snapshot
    cannot differ between the compiled and the raw lane.

    A SubjectContext is bound here too, at assembly time. It is not a
    tool parameter: the compiled lanes read `current` when a call lands,
    so the model cannot name a different subject in an argument. The
    raw lane is absent unless `allow_raw` is set — that flag exists for
    E8's control arm, which deliberately reproduces the pre-ch22 face.

    A GroundingLedger, when passed, is bound to semantic_query at the
    same moment. The agent holds the identical instance, which is how a
    final answer can be checked against the claims of the very result
    set the tool returned; without it the compiled lane still runs, but
    no answer boundary is armed.

    An ApprovalGate, when passed, is installed on the registry itself.
    The loop hands it a one-call grant after a positive decision; the
    tool body still refuses without one.

    `table_docs` and `query_timeout_s` are the two knobs a caller with a
    non-Southwind catalog needs: the blocks get_schema's physical face
    serves, and the default timeout the raw lane's closures start from
    (the model can still pass its own timeout_s within the spec's cap).
    """
    registry = ToolRegistry()
    if gate is not None:
        registry.install_gate(gate)
    graph = RelationshipGraph(manifest) if manifest is not None else None
    planner = make_planner(
        connector, manifest, graph, policy=dry_policy, stats=table_stats
    )
    pool = (
        DualLanePool(connector, manifest, graph=graph) if manifest is not None else None
    )
    registry.register(
        GET_SCHEMA_SPEC,
        lambda tables=None, physical=False: get_schema(
            tables, physical, manifest=manifest, table_docs=table_docs
        ),
    )
    # search_models shares the brief's builder: one index, one scoring
    # pass, two faces — the brief preselects the first read, the tool
    # covers everything the first read missed. Registered only when the
    # index exists: a face that lists a tool it cannot serve is a
    # documented bypass waiting for a caller.
    if builder is not None:
        registry.register(
            SEARCH_MODELS_SPEC,
            lambda question, k=5: search_models(
                question, k, manifest=manifest, builder=builder
            ),
        )
    registry.register(
        INTENT_SPEC,
        lambda metrics, dimensions=None, filters=None, order_by=None, limit=None: (
            compile_query(
                metrics,
                dimensions,
                filters,
                order_by,
                limit,
                manifest=manifest,
                graph=graph,
                subjects=subjects,
            )
        ),
    )
    # SEMANTIC_QUERY_SPEC is the sole declaration of the argument set;
    # forwarding keeps the registry from growing a second copy that could
    # drift when the spec changes.
    registry.register(
        SEMANTIC_QUERY_SPEC,
        lambda **kwargs: semantic_query(
            **kwargs,
            manifest=manifest,
            graph=graph,
            connector=connector,
            planner=planner,
            subjects=subjects,
            ledger=ledger,
        ),
    )
    registry.register(
        SEMANTIC_SQL_SPEC,
        lambda **kwargs: semantic_sql_query(
            **kwargs,
            manifest=manifest,
            subjects=subjects,
            ledger=ledger,
            pool=pool,
        ),
    )
    if allow_raw:
        registry.register(
            RUN_SQL_SPEC,
            lambda sql, row_cap=ROW_CAP, timeout_s=query_timeout_s: checked_run_sql(
                sql,
                connector,
                manifest,
                planner=planner,
                row_cap=row_cap,
                timeout_s=timeout_s,
                ledger=ledger,
            ),
        )
    return registry


def env_registry(
    env: ExecutionEnvironment,
    *,
    manifest: Manifest | None = None,
    dry_policy: DryPolicy | None = None,
    table_stats: TableStats | None = None,
    subjects: SubjectContext | None = None,
    ledger: GroundingLedger | None = None,
    allow_raw: bool = False,
    table_docs: dict[str, str] | None = None,
    query_timeout_s: float = QUERY_TIMEOUT_S,
) -> ToolRegistry:
    """Tools over an ExecutionEnvironment's read-only connection.

    The regex gate stays first — fast rejections, readable errors — but
    it is demoted to a convenience layer: the connection behind it is
    the enforcement, and a write the regex lets through (a CTE-wrapped
    DELETE starts with WITH) dies inside the engine with the engine's
    own refusal. The subject and raw-lane wiring matches
    default_registry exactly; a read-only connection does not make the
    compiled lane less subject-aware.
    """
    from agentdatum.connectors import get_connector

    registry = ToolRegistry()
    graph = RelationshipGraph(manifest) if manifest is not None else None
    connector = get_connector(
        "duckdb", env.connection, guard=threading.Lock(), timeout_s=query_timeout_s
    )
    planner = make_planner(
        connector, manifest, graph, policy=dry_policy, stats=table_stats
    )
    pool = (
        DualLanePool(connector, manifest, graph=graph) if manifest is not None else None
    )
    registry.register(
        GET_SCHEMA_SPEC,
        lambda tables=None, physical=False: get_schema(
            tables, physical, manifest=manifest, table_docs=table_docs
        ),
    )
    registry.register(
        INTENT_SPEC,
        lambda metrics, dimensions=None, filters=None, order_by=None, limit=None: (
            compile_query(
                metrics,
                dimensions,
                filters,
                order_by,
                limit,
                manifest=manifest,
                graph=graph,
                subjects=subjects,
            )
        ),
    )
    # SEMANTIC_QUERY_SPEC is the sole declaration of the argument set;
    # forwarding keeps the registry from growing a second copy that could
    # drift when the spec changes.
    registry.register(
        SEMANTIC_QUERY_SPEC,
        lambda **kwargs: semantic_query(
            **kwargs,
            manifest=manifest,
            graph=graph,
            connector=connector,
            planner=planner,
            subjects=subjects,
            ledger=ledger,
        ),
    )
    registry.register(
        SEMANTIC_SQL_SPEC,
        lambda **kwargs: semantic_sql_query(
            **kwargs,
            manifest=manifest,
            subjects=subjects,
            ledger=ledger,
            pool=pool,
        ),
    )
    if allow_raw:
        registry.register(
            RUN_SQL_SPEC,
            lambda sql, row_cap=ROW_CAP, timeout_s=query_timeout_s: checked_run_sql(
                sql,
                connector,
                manifest,
                planner=planner,
                row_cap=row_cap,
                timeout_s=timeout_s,
                ledger=ledger,
            ),
        )
    return registry


# ---------------------------------------------------------------------------
# The full face: in-process capabilities are present by default
# ---------------------------------------------------------------------------


def _subagent_reading(allow_raw: bool) -> tuple[str, ...]:
    """A sub sees the schema and the compiled read path only. The raw
    lane is absent from the default face, and a sub must not be able to
    request an unplanned statement its parent could not request."""
    if allow_raw:
        return ("get_schema", "run_sql")
    return ("get_schema", "semantic_query", "semantic_sql_query")


def attach_inprocess(
    registry: ToolRegistry,
    model: AgentModel,
    store: SessionStore,
    *,
    allow_raw: bool = False,
    skills_root: Path | None = None,
    sub_budget: Budget | None = None,
    child_names: tuple[str, ...] | None = None,
    sid_prefix: str = "main.",
    qid_prefix: str = "main",
) -> SubagentSpawner:
    """Register dispatch and skill on an existing registry and return
    the spawner that owns the child face.

    Splitting this out of `assemble_registry` is what lets the ch29
    profile assembler own the whole order: base tools, quality probes,
    in-process capabilities, external servers, then the named subset.
    The returned spawner is handed to the tool-face check, which can
    inspect the real child registry instead of a second copy of the
    reading list.

    Registration records a source for each capability. A face with no
    provenance cannot be attributed in an audit view, and an external
    tool that looks built-in would bypass the server-level gate.

    Local imports: subagents.py imports ToolRegistry from this module
    (and agent.py imports tools.py), so a module-scope import would
    close a cycle. Same pattern as compile.py's intent validator.
    """
    from agentdatum.skills import load_skills, make_use_skill_tool
    from agentdatum.subagents import SubagentSpawner, make_dispatch_tool

    root = skills_root or Path(__file__).resolve().parent / "skills"
    budget = sub_budget or Budget(max_turns=8, max_tokens=40_000)
    reading = child_names if child_names is not None else _subagent_reading(allow_raw)
    spawner = SubagentSpawner(model, registry.subset(reading), store)
    dispatch_spec, dispatch = make_dispatch_tool(
        spawner,
        sub_budget=budget,
        sid_prefix=sid_prefix,
        qid_prefix=qid_prefix,
    )
    registry.register(
        dispatch_spec, cast(Callable[..., str], dispatch), source="subagent"
    )
    skill_spec, use_skill = make_use_skill_tool(
        load_skills(root),
        spawner=spawner,
        sub_budget=budget,
        sid_prefix=f"{sid_prefix}skill.",
        qid_prefix=qid_prefix,
    )
    registry.register(skill_spec, use_skill, source="skill")
    return spawner


def assemble_registry(
    connector: Connector,
    model: AgentModel,
    store: SessionStore,
    *,
    manifest: Manifest | None = None,
    dry_policy: DryPolicy | None = None,
    table_stats: TableStats | None = None,
    subjects: SubjectContext | None = None,
    ledger: GroundingLedger | None = None,
    allow_raw: bool = False,
    gate: ApprovalGate | None = None,
    skills_root: Path | None = None,
    sub_budget: Budget | None = None,
    sid_prefix: str = "main.",
    qid_prefix: str = "main",
) -> ToolRegistry:
    """The main loop's full face, as a standalone factory.

    What is eager here is a tool's existence, not its cost. Dispatch
    and skill are registered by default, and whether the model calls
    them is its own decision; a tool the model cannot see is one it
    can never choose, which would move that decision to the assembler.
    A skill's body is still loaded on invoke and a sub still opens
    its own session on dispatch — the definitions are cheap, the work
    is not.

    MCP tools are deliberately absent: they live behind a connection
    and enter through register_external once a server is mounted. A
    factory that cannot start a server cannot honestly register them.
    ch29's profile assembler mounts them explicitly after this call.

    `default_registry` stays the small face for isolated checks and
    for evaluation arms that must control the tool set. Both are
    explicit factories; neither scans anything at import time.
    """
    registry = default_registry(
        connector,
        manifest=manifest,
        dry_policy=dry_policy,
        table_stats=table_stats,
        subjects=subjects,
        ledger=ledger,
        allow_raw=allow_raw,
        gate=gate,
    )
    attach_inprocess(
        registry,
        model,
        store,
        allow_raw=allow_raw,
        skills_root=skills_root,
        sub_budget=sub_budget,
        sid_prefix=sid_prefix,
        qid_prefix=qid_prefix,
    )
    return registry

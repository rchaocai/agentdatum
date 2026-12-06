"""A self-contained HTML report over derived traces.

The terminal views answer one question at a time; a person debugging a
run wants to fold and unfold a tree. This module writes ONE html file
with no external assets, no network calls and no generated timestamp:
the same event logs always produce the same bytes, so the report can be
diffed, tested and archived like the log itself.

Everything here is a projection. SQL and question text are masked at
render time, the log keeps its original bytes, and no tool result set is
copied into the report. The event panel shows a masked payload summary,
not a second copy of the facts.
"""

from __future__ import annotations

import html as html_lib
import json
from collections.abc import Sequence
from dataclasses import dataclass

from agentdatum.session import Event
from agentdatum.trace import (
    MAX_CONTEXT_CHARS,
    SENSITIVE_PATTERNS,
    SessionFamily,
    Span,
    SpanTree,
    context_audit,
    diagnose,
    query_lineage,
    redact,
)

MAX_ATTR_CHARS = 1200
MAX_SQL_CHARS = 700
MAX_PAYLOAD_CHARS = 700
MAX_DEPTH = 12


@dataclass(frozen=True)
class ReportPage:
    """One session (or one family) in the report. `source` says which
    track produced the log, so a reader never mistakes a scripted tick
    for a wall-clock measurement."""

    key: str
    title: str
    source: str
    tree: SpanTree
    events: tuple[Event, ...] = ()
    family: SessionFamily | None = None


def _esc(value: object) -> str:
    return html_lib.escape(str(value), quote=True)


def _active(flag: bool) -> str:
    """Computed outside the f-string: Python 3.11 cannot reuse the
    outer quote character inside an f-string expression."""
    return ' class="active"' if flag else ""


def _mask_obj(value: object, patterns: Sequence[str]) -> object:
    """Masking applies to nested payloads too, not just the top-level
    SQL string; a name hidden inside args is still a leaked name."""
    if isinstance(value, str):
        return redact(value, patterns)
    if isinstance(value, dict):
        return {str(k): _mask_obj(v, patterns) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask_obj(v, patterns) for v in value]
    return value


def _masked_text(value: str | None, patterns: Sequence[str], limit: int) -> str:
    raw = redact(value or "", patterns)
    if len(raw) > limit:
        raw = raw[:limit] + f"\n... [truncated {len(raw) - limit} chars]"
    return _esc(raw)


def _json(value: object, patterns: Sequence[str], limit: int) -> str:
    raw = json.dumps(
        _mask_obj(value, patterns), ensure_ascii=False, sort_keys=True, indent=2
    )
    if len(raw) > limit:
        raw = raw[:limit] + f"\n... [truncated {len(raw) - limit} chars]"
    return _esc(raw)


def _children(tree: SpanTree) -> dict[str | None, list[Span]]:
    index: dict[str | None, list[Span]] = {}
    for span in tree.spans:
        index.setdefault(span.parent_id, []).append(span)
    return index


def _span_node(
    span: Span,
    index: dict[str | None, list[Span]],
    patterns: Sequence[str],
    depth: int = 0,
) -> str:
    kids = index.get(span.span_id, [])
    opened = " open" if depth < 2 else ""
    parts = [
        f'<details class="span s-{_esc(span.status)}"{opened}>',
        "<summary>",
        '<span class="dot"></span>',
        f'<span class="nm">{_esc(span.name)}</span>',
        f'<span class="chip">{_esc(span.kind)}</span>',
        f'<span class="m">{span.duration_ms:.0f}ms</span>',
        f'<span class="m">#{span.start_seq}→#{span.end_seq}</span>',
    ]
    if span.kind == "tool" and span.attributes.get("result_hash"):
        parts.append(
            f'<span class="hash">{_esc(span.attributes["result_hash"])}</span>'
        )
    if span.attributes.get("error.type"):
        parts.append(f'<span class="err">{_esc(span.attributes["error.type"])}</span>')
    if span.kind == "step":
        used = span.attributes.get("tokens_total")
        parts.append(f'<span class="m">total={_esc(used)}</span>')
    parts.append("</summary>")
    parts.append(
        '<details class="attrs"><summary>属性</summary><pre>'
        + _json(span.attributes, patterns, MAX_ATTR_CHARS)
        + "</pre></details>"
    )
    if kids:
        parts.append('<div class="kids">')
        if depth < MAX_DEPTH:
            for kid in kids:
                parts.append(_span_node(kid, index, patterns, depth + 1))
        else:
            parts.append('<p class="hint">更深层级超过显示上限，已省略。</p>')
        parts.append("</div>")
    parts.append("</details>")
    return "".join(parts)


def _tree_html(tree: SpanTree, patterns: Sequence[str]) -> str:
    return _span_node(tree.root(), _children(tree), patterns)


def _overview_panel(page: ReportPage, patterns: Sequence[str]) -> str:
    tree = page.tree
    diagnosis = diagnose(tree)
    return "".join(
        [
            '<div class="kv">',
            f"<div><b>会话</b> {_esc(tree.session_id)}</div>",
            f"<div><b>题号</b> {_esc(tree.qid)}</div>",
            f'<div><b>停止原因</b> <span class="s-{_esc(tree.stopped)}">'
            f"{_esc(tree.stopped)}</span></div>",
            f"<div><b>归因</b> {_esc(diagnosis.layer)} · "
            f"{_esc(diagnosis.evidence)}</div>",
            f"<div><b>下钻次数</b> {diagnosis.drills}</div>",
            f"<div><b>span / 事件</b> {len(tree.spans)} / {len(page.events)}</div>",
            "</div>",
            '<div class="tools">',
            '<button type="button" data-action="expand">全部展开</button>',
            '<button type="button" data-action="collapse">全部折叠</button>',
            "</div>",
            '<p class="hint">每一行是一个 span。点击行首展开子 span 与该 span 的属性；'
            "耗时由配对事件的时间戳相减得到，不是运行时另记的计时。</p>",
            '<div class="tree">',
            _tree_html(tree, patterns),
            "</div>",
        ]
    )


def _lineage_panel(tree: SpanTree, patterns: Sequence[str]) -> str:
    lineage = query_lineage(tree)
    rows = [
        f'<div class="q">{_esc(redact(lineage.question, patterns))}</div>',
        '<ol class="chain">',
    ]
    for step in lineage.steps:
        sql = _masked_text(step.sql, patterns, MAX_SQL_CHARS) if step.sql else ""
        sql_block = (
            f"<details><summary>SQL</summary><pre>{sql}</pre></details>" if sql else ""
        )
        rows.append(
            f'<li><div class="step">#{step.seq} <b>{_esc(step.tool)}</b> '
            f'<span class="chip">{_esc(step.source)}</span> '
            f"ok={_esc(step.ok)} rows={_esc(step.rows)} "
            f"error={_esc(step.error_kind)}</div>"
            f'<div class="hash">result_hash {_esc(step.result_hash)}</div>'
            f"{sql_block}</li>"
        )
    rows.append("</ol>")
    rows.append(
        f'<div class="foot">final_sql_hash={_esc(lineage.final_sql_hash)} · '
        "日志没有最终结果集，血缘到终答 SQL 的文本为止。</div>"
    )
    return "".join(rows)


def _budget_panel(tree: SpanTree) -> str:
    rows = [
        "<table><thead><tr><th>轮次</th><th>input</th><th>output</th>"
        "<th>工具</th><th>耗时</th><th>累计</th></tr></thead><tbody>"
    ]
    total_in = total_out = 0
    for span in tree.by_kind("step"):
        a = span.attributes
        i, o = (
            a.get("gen_ai.usage.input_tokens", 0),
            a.get("gen_ai.usage.output_tokens", 0),
        )
        total_in += i
        total_out += o
        tools = sum(1 for t in tree.by_kind("tool") if t.parent_id == span.span_id)
        rows.append(
            f"<tr><td>{_esc(span.name)}</td><td>{_esc(i)}</td>"
            f"<td>{_esc(o)}</td><td>{tools}</td>"
            f"<td>{span.duration_ms:.0f}ms</td>"
            f"<td>{_esc(a.get('tokens_total'))}</td></tr>"
        )
    rows.append("</tbody></table>")
    root = tree.root()
    rows.append(
        f'<div class="foot">合计 in={total_in} out={total_out} '
        f"tokens={total_in + total_out} · "
        f"warnings={len(root.attributes.get('warnings', []))} "
        f"exceeded={len(root.attributes.get('exceeded', []))} · "
        f"stop_reason={_esc(root.attributes.get('stop_reason'))}</div>"
    )
    return "".join(rows)


def _family_panel(page: ReportPage, patterns: Sequence[str]) -> str:
    family = page.family
    if family is None:
        return '<p class="hint">这份日志不是计划编排会话，没有会话组视图。</p>'
    rows = [
        f'<div class="kv"><div><b>编排会话</b> {_esc(family.root.session_id)}</div>'
        f"<div><b>计划步骤</b> {len(family.root.by_kind('plan_step'))}</div>"
        f"<div><b>缺失链接</b> {len(family.missing)}</div></div>",
        '<p class="hint">关联键是事件里写下的 <code>step_started.session</code>，'
        "每份步骤日志各自派生一棵树。</p>",
        '<div class="tree">',
        _tree_html(family.root, patterns),
        "</div>",
    ]
    for step in family.steps:
        if step.tree is None:
            rows.append(
                f'<div class="missing">{_esc(step.step_id)} · '
                f"{_esc(step.session_id)} · MISSING（日志文件不在磁盘上）</div>"
            )
            continue
        rows.append(
            f'<details open class="family-step"><summary>'
            f"<b>{_esc(step.step_id)}</b> · {_esc(step.session_id)} · "
            f"{_esc(step.tree.stopped)} · {len(step.tree.spans)} spans</summary>"
            + _tree_html(step.tree, patterns)
            + "</details>"
        )
    return "".join(rows)


def _events_panel(page: ReportPage, patterns: Sequence[str]) -> str:
    rows = [
        '<p class="hint">事件日志是事实源。这里列 payload 摘要，受当前视图策略'
        "与长度上限约束；完整原文见「原文」面板，磁盘上的 JSONL 始终是未删改的"
        "事实源。</p>",
        '<div class="events">',
    ]
    for event in page.events:
        raw = json.dumps(_mask_obj(event.payload, patterns), ensure_ascii=False)
        if len(raw) > MAX_PAYLOAD_CHARS:
            raw = raw[:MAX_PAYLOAD_CHARS] + " ...[truncated]"
        rows.append(
            f"<details><summary>#{event.seq} <b>{_esc(event.kind)}</b> "
            f'<span class="ts">{_esc(event.ts)}</span></summary>'
            f"<pre>{_esc(raw)}</pre></details>"
        )
    rows.append("</div>")
    return "".join(rows)


def _context_panel(
    page: ReportPage, patterns: Sequence[str], *, raw: bool = False
) -> str:
    audit = context_audit(page.events)
    if audit is None:
        return (
            '<p class="hint">这份日志没有检索 span：运行时没有挂 '
            "ContextBuilder，或它来自本章之前的章节。没有选中记录，"
            "就没有可以核对的上下文。</p>"
        )
    rows = [
        '<div class="kv">'
        f"<div><b>检索器</b> {_esc(audit.retriever)}</div>"
        f"<div><b>分词</b> {_esc(audit.tokenizer)}</div>"
        f"<div><b>score floor</b> {audit.score_floor:g}</div>"
        f"<div><b>token 预算</b> {_esc(audit.token_budget)}</div>"
        f"<div><b>实际占用</b> {_esc(audit.tokens)}</div>"
        f"<div><b>整段指纹</b> {_esc(audit.text_hash)}</div>"
        f"<div><b>逐块核对</b> {audit.matched}/{audit.total}</div>"
        "</div>",
        '<p class="hint">指纹把检索 span 声明的每一块，与 system message '
        "里模型实际读到的那一块比对。缺块、换块、改一个字符都会让 "
        "matched 下降；块内定义本身是否正确不在这份检查里。</p>",
        "<table><thead><tr><th>来源</th><th>位置</th><th>得分</th>"
        "<th>tokens</th><th>字符</th><th>声明指纹</th><th>核对</th>"
        "</tr></thead><tbody>",
    ]
    for entry in audit.entries:
        source = str(entry.get("source"))
        verdict = "一致" if source in audit.matched_sources else "不一致"
        rows.append(
            f"<tr><td>{_esc(redact(source, patterns))}</td>"
            f"<td>{_esc(entry.get('position'))}</td>"
            f"<td>{float(entry.get('score', 0)):.4f}</td>"
            f"<td>{_esc(entry.get('tokens'))}</td>"
            f"<td>{_esc(entry.get('chars'))}</td>"
            f"<td><code>{_esc(entry.get('hash'))}</code></td>"
            f"<td>{verdict}</td></tr>"
        )
    rows.append("</tbody></table>")
    active = () if raw else patterns
    rows.append(
        '<p class="hint">检索块正文按 <code>[source]</code> 头从 system message '
        "切回。日志里只有这一份文本，这里是它的投影：脱敏视图先打码，"
        "原文视图完整展开；被改动过的块会显示实际进入提示词的文字。</p>"
    )
    for block in audit.blocks:
        text = block.text if raw else redact(block.text, active)
        if not raw and len(text) > MAX_CONTEXT_CHARS:
            text = (
                text[:MAX_CONTEXT_CHARS]
                + f"\n... [truncated {len(text) - MAX_CONTEXT_CHARS} chars]"
            )
        verdict = "一致" if block.matched else "不一致"
        rows.append(
            f'<details open class="rawblock"><summary>'
            f"<b>{_esc(redact(block.source, active))}</b> · "
            f"{_esc(block.position)} · 指纹 {_esc(block.observed_hash)} · "
            f"{verdict}</summary><pre>{_esc(text)}</pre></details>"
        )
    return "".join(rows)


def _guardrail_panel(page: ReportPage) -> str:
    spans = page.tree.by_kind("guardrail")
    rows = [
        '<p class="hint">拦截不是新写的事件。预算决策来自 '
        "budget_warning / budget_exceeded，契约拒绝来自 "
        "tool_result.error.kind；两者都在原来的日志里。</p>",
        "<table><thead><tr><th>事件序号</th><th>层</th><th>动作</th>"
        "<th>维度 / 类型</th><th>所属轮次</th></tr></thead><tbody>",
    ]
    for s in spans:
        a = s.attributes
        label = a.get("guardrail.kind") or a.get("guardrail.dimension") or "-"
        rows.append(
            f"<tr><td>#{s.start_seq}</td>"
            f"<td>{_esc(a.get('guardrail.layer'))}</td>"
            f"<td>{_esc(a.get('guardrail.action'))}</td>"
            f"<td>{_esc(label)}</td>"
            f"<td>{_esc(s.parent_id)}</td></tr>"
        )
    rows.append("</tbody></table>")
    if not spans:
        rows.append('<p class="hint">这次运行没有触发拦截。</p>')
    return "".join(rows)


def _raw_panel(page: ReportPage, *, raw: bool) -> str:
    """The unabridged view. Two separate renderings, not one file with a
    hidden copy: a masked report that embeds the original text would
    only look masked to someone who never opens the page source.

    In raw mode every payload is written verbatim (escaped, never
    masked, never truncated). The system message carries the retrieved
    context blocks; tool_result carries the rows a query returned — the
    two things a developer usually needs when the answer looks wrong.
    """
    if not raw:
        return (
            '<p class="hint">当前是脱敏视图，本文件不嵌入任何未脱敏文本。'
            "原文视图是同一批事件日志的另一个本地文件，由页面顶部的链接打开；"
            "切换视图不重跑运行，也不改动日志。</p>"
        )
    rows = [
        '<p class="hint">以下内容直接取自事件 payload：未经打码、未经截断，'
        "只做 HTML 转义。system message 含注入的检索块全文，"
        "tool_result 含查询返回的全部行，两者默认展开。</p>",
        '<div class="events">',
    ]
    for event in page.events:
        payload = event.payload
        label = ""
        if event.kind == "message_added" and payload.get("kind") == "system":
            label = "system message（含注入的检索块全文）"
            body = str(payload.get("text", ""))
        elif event.kind == "tool_result":
            label = "tool_result.output（查询返回的全部行）"
            body = str(payload.get("output", ""))
        if label:
            rows.append(
                f'<details open class="rawblock"><summary>#{event.seq} '
                f"<b>{label}</b></summary><pre>{_esc(body)}</pre></details>"
            )
    for event in page.events:
        body = json.dumps(event.payload, ensure_ascii=False, sort_keys=True, indent=2)
        rows.append(
            f"<details><summary>#{event.seq} <b>{_esc(event.kind)}</b> "
            f'<span class="ts">{_esc(event.ts)}</span> · 完整 payload</summary>'
            f"<pre>{_esc(body)}</pre></details>"
        )
    rows.append("</div>")
    return "".join(rows)


_PANELS = (
    ("overview", "概览"),
    ("lineage", "血缘"),
    ("budget", "预算"),
    ("context", "上下文"),
    ("guardrail", "护栏"),
    ("family", "会话组"),
    ("events", "事件"),
    ("raw", "原文"),
)


def _page_section(
    page: ReportPage, patterns: Sequence[str], active: bool, *, raw: bool
) -> str:
    panels = {
        "overview": _overview_panel(page, patterns),
        "lineage": _lineage_panel(page.tree, patterns),
        "budget": _budget_panel(page.tree),
        "context": _context_panel(page, patterns, raw=raw),
        "guardrail": _guardrail_panel(page),
        "family": _family_panel(page, patterns),
        "events": _events_panel(page, patterns),
        "raw": _raw_panel(page, raw=raw),
    }
    tabs = "".join(
        f'<button type="button" data-tab="{key}"{_active(key == "overview")}>'
        f"{label}</button>"
        for key, label in _PANELS
    )
    sections = "".join(
        f'<div class="tabpanel{" active" if key == "overview" else ""}" '
        f'data-panel="{key}">{panels[key]}</div>'
        for key, _ in _PANELS
    )
    active_cls = " active" if active else ""
    return "".join(
        [
            f'<section class="page{active_cls}" id="page-{_esc(page.key)}">',
            '<div class="page-head">',
            f"<h2>{_esc(page.title)}</h2>",
            f'<span class="source">{_esc(page.source)}</span>',
            "</div>",
            f'<div class="tabs">{tabs}</div>',
            sections,
            "</section>",
        ]
    )


def render_report(
    pages: Sequence[ReportPage],
    *,
    patterns: Sequence[str] = SENSITIVE_PATTERNS,
    raw: bool = False,
    raw_href: str = "trace-raw.html",
    masked_href: str = "trace.html",
) -> str:
    """Build one HTML file from derived traces. Pure function of the
    pages: no clock, no uuid, no random ordering.

    raw=True renders the same facts without masking or truncation in the
    原文 panel. It is a SEPARATE file on purpose: a masked report that
    also carried the original text would only look masked to a reader
    who never opens the page source. The two hrefs are parameters so a
    report rendered into another directory can still link to its own
    counterpart instead of pointing at a file that is not there.
    """
    if not pages:
        raise ValueError("report needs at least one page")
    keys = [page.key for page in pages]
    if len(set(keys)) != len(keys):
        raise ValueError("report page keys must be unique")
    nav = "".join(
        f'<button type="button" data-page="{_esc(page.key)}"{_active(i == 0)}>'
        f"{_esc(page.title)}"
        f'<span class="ns">{_esc(page.source)}</span></button>'
        for i, page in enumerate(pages)
    )
    effective = () if raw else patterns
    sections = "".join(
        _page_section(page, effective, active=(i == 0), raw=raw)
        for i, page in enumerate(pages)
    )
    mask_note = "关闭（原文视图）" if raw else "视图层列名打码"
    if raw:
        mode = (
            '<div class="modebar raw"><b>未脱敏原文视图</b> · 含完整 system prompt、'
            "检索块、SQL 与查询结果。仅供本地排查，勿外发、勿提交。"
            f'<a href="{_esc(masked_href)}">返回脱敏视图</a></div>'
        )
    else:
        mode = (
            '<div class="modebar"><b>脱敏视图</b> · 本文件不嵌入未脱敏原文。'
            f'<a href="{_esc(raw_href)}">打开原文视图（本地排查用）</a></div>'
        )
    total_spans = sum(len(page.tree.spans) for page in pages)
    total_events = sum(len(page.events) for page in pages)
    return "".join(
        [
            "<!doctype html>",
            '<html lang="zh-CN"><head><meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width, initial-scale=1">',
            "<title>agentdatum · 运行轨迹报告</title>",
            f"<style>{_CSS}</style></head><body>",
            "<header>",
            "<h1>agentdatum · 运行轨迹报告</h1>",
            '<p class="sub">事实源是事件日志；本文件是派生视图，不重跑模型，'
            "不改写日志。</p>",
            '<div class="kv">',
            f"<div><b>会话 / 会话组</b> {len(pages)} 页</div>",
            f"<div><b>span 合计</b> {total_spans}</div>",
            f"<div><b>事件合计</b> {total_events}</div>",
            f"<div><b>脱敏</b> {mask_note}</div>",
            "</div>",
            mode,
            "</header>",
            f'<nav class="pages">{nav}</nav>',
            f"<main>{sections}</main>",
            "<footer>",
            "<p>边界：脚本运行的耗时是固定时钟的刻度差，不是性能测量；"
            "模型实际运行日志的时间戳是系统时间，由同一派生函数读出。"
            "日志里没有最终结果集，血缘只到终答 SQL 的文本指纹。"
            "绕过事件日志的操作不会出现在任何视图里。"
            "采样、集中收集与跨服务上下文传播不在本报告范围内。"
            "原文视图是同一份日志的另一种视图策略，产物留在被忽略的运行目录，"
            "不随仓库分发。</p>",
            "</footer>",
            f"<script>{_JS}</script></body></html>",
        ]
    )


_CSS = """
:root{color-scheme:light;--bg:#f6f7f9;--card:#fff;--line:#d8dee6;
--ink:#1f2328;--muted:#5b6675;--ok:#1a7f37;--err:#cf222e;--warn:#9a6700}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Segoe UI",sans-serif}
header,footer{max-width:1180px;margin:0 auto;padding:22px 24px}
h1{font-size:21px;margin:0 0 4px}h2{font-size:17px;margin:0}
.sub,.hint,.foot{color:var(--muted);font-size:13px}
.kv{display:flex;flex-wrap:wrap;gap:8px 22px;margin-top:10px;font-size:13px}
.kv b{color:var(--muted);font-weight:600;margin-right:6px}
.modebar{margin:12px 0 0;padding:9px 12px;border:1px solid var(--line);
border-left:3px solid #0969da;background:var(--card);border-radius:6px;font-size:13px}
.modebar.raw{border-left-color:var(--err);background:#fff5f5}
.modebar b{margin-right:6px}
.modebar a{color:#0969da;margin-left:10px}
details.rawblock{margin:8px 0;border-left:3px solid #0969da;padding-left:10px}
details.rawblock>summary{cursor:pointer;font-weight:600}
nav.pages{max-width:1180px;margin:0 auto;padding:0 24px;display:flex;
flex-wrap:wrap;gap:6px}
nav.pages button{cursor:pointer;border:1px solid var(--line);background:var(--card);
border-radius:8px;padding:8px 12px;text-align:left;color:var(--ink);font-size:13px}
nav.pages button.active{border-color:#0969da;box-shadow:0 0 0 2px #0969da22}
nav.pages .ns{display:block;color:var(--muted);font-size:11px}
main{max-width:1180px;margin:14px auto;padding:0 24px}
section.page{display:none;background:var(--card);border:1px solid var(--line);
border-radius:10px;padding:18px}
section.page.active{display:block}
.page-head{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap}
.source{color:var(--muted);font-size:12px}
.tabs{display:flex;gap:4px;border-bottom:1px solid var(--line);margin:14px 0}
.tabs button{cursor:pointer;border:0;background:none;padding:8px 14px;
color:var(--muted);font-size:13px;border-bottom:2px solid transparent}
.tabs button.active{color:#0969da;border-bottom-color:#0969da}
.tabpanel{display:none}.tabpanel.active{display:block}
.tools{margin:10px 0}
.tools button{cursor:pointer;border:1px solid var(--line);background:var(--bg);
border-radius:6px;padding:4px 10px;margin-right:6px;font-size:12px}
.tree,.events,.chain{font-size:13px}
details.span{margin:4px 0;border-left:2px solid var(--line);padding-left:10px}
details.span>summary{cursor:pointer;display:flex;flex-wrap:wrap;
align-items:center;gap:8px;padding:3px 0;list-style:none}
details.span>summary::-webkit-details-marker{display:none}
.dot{width:8px;height:8px;border-radius:50%;background:var(--muted);display:inline-block}
.s-ok .dot{background:var(--ok)}
.s-error .dot{background:var(--err)}
.s-unfinished .dot{background:var(--warn)}
.nm{font-weight:600}.m,.ts,.chip,.hash,.err{color:var(--muted);font-size:12px}
.chip{border:1px solid var(--line);border-radius:4px;padding:0 5px}
.hash{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
.err{color:var(--err)}
details.attrs{margin:3px 0 7px;border-left:0;padding-left:0}
details.attrs>summary{cursor:pointer;color:var(--muted);font-size:12px;
list-style:none}
details.attrs>summary::-webkit-details-marker{display:none}
.attrs pre,.events pre,.chain pre{margin:4px 0 8px;padding:9px;
background:#f6f8fa;border:1px solid var(--line);border-radius:6px;
white-space:pre-wrap;word-break:break-word;font-size:12px;
font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
.kids{margin-left:12px}
.chain{padding-left:20px}.chain li{margin:10px 0}
.q{padding:9px;background:#f6f8fa;border-radius:6px;margin-bottom:10px}
.step{font-size:13px}
table{border-collapse:collapse;width:100%;font-size:13px}
th,td{border-bottom:1px solid var(--line);padding:6px 8px;text-align:left}
th{color:var(--muted);font-weight:600}
.family-step{margin:8px 0;border:1px solid var(--line);border-radius:6px;padding:8px}
.family-step>summary{cursor:pointer}
.missing{color:var(--err);padding:8px}
footer p{border-top:1px solid var(--line);padding-top:12px;margin:0}
"""


_JS = """
(function(){
  var pages=document.querySelectorAll('nav.pages [data-page]');
  var sections=document.querySelectorAll('section.page');
  function showPage(key){
    pages.forEach(function(b){b.classList.toggle('active',b.dataset.page===key)});
    sections.forEach(function(s){s.classList.toggle('active',s.id==='page-'+key)});
  }
  pages.forEach(function(b){b.addEventListener('click',function(){showPage(b.dataset.page)})});
  document.querySelectorAll('.tabs [data-tab]').forEach(function(b){
    b.addEventListener('click',function(){
      var page=b.closest('section.page');
      page.querySelectorAll('.tabs [data-tab]').forEach(function(x){
        x.classList.toggle('active',x===b)});
      page.querySelectorAll('.tabpanel').forEach(function(p){
        p.classList.toggle('active',p.dataset.panel===b.dataset.tab)});
    });
  });
  document.querySelectorAll('[data-action]').forEach(function(b){
    b.addEventListener('click',function(){
      var page=b.closest('section.page');
      page.querySelectorAll('details').forEach(function(d){
        d.open=(b.dataset.action==='expand')});
    });
  });
})();
"""

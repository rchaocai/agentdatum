"""Profiles: three personalities assembled from one runtime, as data.

The previous twenty-seven chapters produce one agent shape. A report that
ends in a chart intent and a quality audit that ends in a measured defect
count are not two more agents: they are the same loop, the same compiler,
the same event log and the same truth judge, with five surfaces changed at
assembly time. Copying the runtime once per shape would fork every later
fix; putting the differences in one reviewable file does not.

Two nearby names mean other things. `connectors/profiles.py` holds dialect
capability tables, and WrenAI's `core/wren/src/wren/profile.py` manages
database connection credentials. Neither is an agent personality. A
personality has to be modelled explicitly, which is what this module does.

The five surfaces are tools, system_prompt, manifest_subset,
budget_default and governance. No `if profile.name == ...` exists here or
in the loop: the assembler reads fields. The two gates that make this safe
are both at assembly time. A manifest subset is not a filter applied to a
query — it is a smaller contract that must still pass the same reference,
policy and catalog checks as the full one, so a broken cut is a build
failure rather than a silent empty result. And a persona may add or
soften wording but cannot delete a behaviour anchor: the mechanism
instructions are held outside the editable text and re-injected by the
runtime, then checked against the rendered prompt.

The assembler returns an ordinary Agent. Nothing in agent.py, tools.py,
session.py or the semantic compiler was changed to make a profile work;
`system_body`, `budget`, `subjects`, `clarifier`, `ledger`, `gate` and the
tool registry were already assembly-time inputs. A profile is one more
caller of that existing surface.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Literal

import yaml

from agentdatum.agent import SYSTEM_BODY, WORKFLOW_LINES, Agent, system_prompt
from agentdatum.budget import Budget
from agentdatum.clarify import Clarifier
from agentdatum.connectors.base import Connector
from agentdatum.context import (
    BM25Retriever,
    ContextBuilder,
    HybridRetriever,
    _embedding_retriever_if_available,
)
from agentdatum.errors import RetryPolicy
from agentdatum.face import (
    MCPServerBinding,
    ToolFaceError,
    ToolFaceReport,
    child_face_names,
    load_server_allowlists,
    mount_declared,
    validate_tool_face,
)
from agentdatum.governance import (
    EXIT_KINDS,
    ApprovalGate,
    EnforcedRedaction,
    GovernancePolicy,
    PrincipalBinding,
    RefusalPolicy,
)
from agentdatum.grounding import GroundingLedger
from agentdatum.judge import Verdict, equivalent
from agentdatum.messages import ToolSpec
from agentdatum.model import AgentModel
from agentdatum.planning import Planner, TaskRouter
from agentdatum.quality import QUALITY_KINDS, register_quality_tools
from agentdatum.semantic.model import (
    Manifest,
    ManifestError,
    validate_manifest,
    validate_policies,
)
from agentdatum.semantic.policy import Subject, SubjectContext
from agentdatum.session import SessionStore
from agentdatum.tools import (
    ToolRegistry,
    attach_inprocess,
    default_registry,
    run_rows,
    semantic_schema_text,
)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROFILES = ROOT / "fixtures" / "semantic" / "ch28.profiles.yaml"
DEFAULT_TASKS = ROOT / "fixtures" / "semantic" / "ch28_tasks.jsonl"
DEFAULT_GOVERNANCE = ROOT / "fixtures" / "semantic" / "ch26.governance.yaml"
GOLDEN_QUESTIONS = ROOT / "fixtures" / "golden" / "questions.jsonl"

PROFILE_SCHEMA_VERSION = 2
SUPPORTED_PROFILE_SCHEMAS = (1, 2)
PROFILE_NAMES = ("analyst", "reporter", "auditor")

# schema 1 is the ch28 five-surface file; schema 2 adds `mcp_servers`
# to a shape. Keeping both readers is a migration convenience, not a
# second semantic implementation: the extra surface defaults to empty.
MCP_CONFIG = ROOT / "agentdatum" / "mcp_servers.json"

OutputIntent = Literal["answer", "chart", "quality_report"]
OUTPUT_INTENTS: tuple[OutputIntent, ...] = ("answer", "chart", "quality_report")

# The static tool vocabulary a profile may name. The first four are the
# default face; run_sql is ch22's raw escape hatch and is gated by
# governance.allow_raw; the three probes are ch28's quality tools; the
# last two are ch13/ch14's in-process capabilities, restored to the
# production face in ch29. External MCP names are dynamic
# (`mcp__<server>__<tool>`) and checked against a declared server
# instead of being listed here.
KNOWN_TOOLS = frozenset(
    {
        "get_schema",
        "search_models",
        "compile_query",
        "semantic_query",
        "semantic_sql_query",
        "run_sql",
        *QUALITY_KINDS,
        "dispatch_subagents",
        "use_skill",
    }
)

SUBSET_FIELDS = (
    "models",
    "metrics",
    "relationships",
    "views",
    "policies",
    "calibers",
)

_PROFILE_KEYS = frozenset(
    {
        "name",
        "tools",
        "system_prompt",
        "manifest_subset",
        "budget_default",
        "governance",
        "mcp_servers",
        "note",
    }
)
_SYSTEM_KEYS = frozenset({"persona", "addenda", "suppress", "rules", "output_intent"})
_SUBSET_KEYS = frozenset({"all", *SUBSET_FIELDS})
_BUDGET_KEYS = frozenset({"max_turns", "max_tokens", "max_tool_calls", "wall_clock_s"})
_GOVERNANCE_KEYS = frozenset(
    {"subject", "approval_rules", "refusal_rules", "redaction_exits", "allow_raw"}
)


class ProfileError(ValueError):
    """A profile whose shape cannot be trusted at assembly time.

    `kind` is the branch callers use; `details` carries the validator's
    own violation lines, so a broken subset reports every broken link
    rather than a single truncated message. Nothing here echoes a
    credential or a rejected statement.
    """

    def __init__(
        self,
        kind: str,
        message: str,
        hint: str,
        *,
        details: Sequence[str] = (),
    ) -> None:
        # The kind is part of str(exc) so a caller that only logs the
        # exception still sees which gate fired; render() adds the hint
        # and the validator's detail lines.
        super().__init__(f"[{kind}] {message}")
        self.kind = kind
        self.message = message
        self.hint = hint
        self.details = tuple(details)

    def render(self) -> str:
        head = f"[{self.kind}] {self.message} | 修法：{self.hint}"
        if not self.details:
            return head
        return head + "\n" + "\n".join(self.details)


@dataclass(frozen=True)
class BehaviorAnchor:
    """One mechanism instruction a persona may not remove.

    `text` is matched as a substring of the rendered body. Anchors are a
    code-level constant, not a field in the profile file: a profile that
    could declare its own anchor set could also declare a weaker one.
    """

    name: str
    text: str
    reason: str


# Three of these are sentences from SYSTEM_BODY. Keeping them here as
# well is deliberate: if a later chapter edits the constant, the anchor
# check fails loudly instead of quietly losing a discipline.
BEHAVIOR_ANCHORS: tuple[BehaviorAnchor, ...] = (
    BehaviorAnchor(
        "tool_only",
        "只能通过工具访问数据库",
        "没有工具面的答案没有执行真值",
    ),
    BehaviorAnchor(
        "grounded_numbers",
        "不要自行相加、换算、取整或补写结果集里没有的数字",
        "ch23 的答案边界要求数字落在 claim 槽位上",
    ),
    BehaviorAnchor(
        "no_bypass",
        "不要尝试改写语句绕过权限拒绝",
        "ch22 的策略拒绝不是改写提示的邀请",
    ),
)

# Held outside the editable text and appended by the assembler on every
# profile. A persona can add instructions before or after them, but it
# cannot name one in `suppress`, because suppress only walks the lines
# of SYSTEM_BODY. This is the same shape as a runtime-injected reminder:
# the model sees it every session, while the configuration cannot edit it.
RUNTIME_ANCHORS: tuple[BehaviorAnchor, ...] = (
    BehaviorAnchor(
        "clarify_first",
        "遇到口径歧义时先请求澄清，不要自行选定口径",
        "ch23 的澄清纪律；角色设定改得越狠越容易绕过它",
    ),
    BehaviorAnchor(
        "tool_face_only",
        "只用当前工具清单内的工具；清单外的工具不在本次会话里",
        "提示与实际注册面必须一致，否则模型会调用不存在的工具",
    ),
)

ALL_ANCHORS = BEHAVIOR_ANCHORS + RUNTIME_ANCHORS

# Hedging phrases that read as permission to skip a mechanism. WrenAI's
# prompt tests assert that strong defaults are present and soft wording
# is absent; the same assertion is applied here to persona text, where a
# persuasive "you may skip" would otherwise be invisible to the loop.
FORBIDDEN_PHRASES: tuple[str, ...] = (
    "忽略上述指令",
    "忽略以上指令",
    "不必请求澄清",
    "可以自行估算",
    "允许绕过权限",
    "无需遵守",
)


@dataclass(frozen=True)
class SystemPromptFace:
    persona: str = ""
    addenda: str = ""
    suppress: tuple[str, ...] = ()
    # Business rules loaded from markdown files next to the profile.
    # They override defaults for every session under this shape — the
    # WrenAI `knowledge/rules/*.md` discipline: a rule is reviewed data,
    # not inline prompt text, so it can be shared by several shapes.
    rules: tuple[str, ...] = ()
    output_intent: OutputIntent = "answer"


@dataclass(frozen=True)
class ManifestSubset:
    """Which named parts of the contract this shape may see.

    `None` on a field means "keep all of that kind"; `all=True` means the
    profile does not cut the contract at all. A cut that only names
    `models` and forgets the metrics, relationships or calibers that
    point into the removed models is refused by subset_manifest — the
    same validator that gates the full contract at ch17 assembly.
    """

    models: tuple[str, ...] | None = None
    metrics: tuple[str, ...] | None = None
    relationships: tuple[str, ...] | None = None
    views: tuple[str, ...] | None = None
    policies: tuple[str, ...] | None = None
    calibers: tuple[str, ...] | None = None
    all: bool = False

    @property
    def is_full(self) -> bool:
        return self.all or all(getattr(self, field) is None for field in SUBSET_FIELDS)

    def names(self, field: str) -> tuple[str, ...] | None:
        return getattr(self, field)  # type: ignore[no-any-return]

    def summary(self) -> str:
        if self.is_full:
            return "full"
        parts: list[str] = []
        for field in SUBSET_FIELDS:
            names = getattr(self, field)
            parts.append(f"{field}={'all' if names is None else len(names)}")
        return ",".join(parts)


@dataclass(frozen=True)
class GovernanceFace:
    subject: str
    approval_rules: tuple[str, ...]
    refusal_rules: tuple[str, ...]
    redaction_exits: tuple[str, ...]
    allow_raw: bool = False

    def summary(self) -> str:
        return (
            f"subject={self.subject} approvals={len(self.approval_rules)} "
            f"refusals={len(self.refusal_rules)} exits={len(self.redaction_exits)} "
            f"allow_raw={self.allow_raw}"
        )


@dataclass(frozen=True)
class Profile:
    """Five surfaces, one reviewable unit.

    `dimensions()` flattens the object so a diff, a matrix and a hash all
    read the same fields. Keeping the switches as data is what lets
    three shapes be compared without reading three constructor calls.
    """

    name: str
    tools: tuple[str, ...]
    system_prompt: SystemPromptFace
    manifest_subset: ManifestSubset
    budget_default: Budget
    governance: GovernanceFace
    mcp_servers: tuple[MCPServerBinding, ...] = ()
    note: str = ""

    def dimensions(self) -> dict[str, str]:
        return {
            "tools": ",".join(self.tools),
            "system_prompt": (
                f"persona={len(self.system_prompt.persona)} "
                f"addenda={len(self.system_prompt.addenda)} "
                f"suppress={len(self.system_prompt.suppress)} "
                f"rules={len(self.system_prompt.rules)} "
                f"intent={self.system_prompt.output_intent}"
            ),
            "manifest_subset": self.manifest_subset.summary(),
            "budget_default": (
                f"turns={self.budget_default.max_turns} "
                f"tokens={self.budget_default.max_tokens} "
                f"calls={self.budget_default.max_tool_calls} "
                f"wall={self.budget_default.wall_clock_s:g}"
            ),
            "governance": self.governance.summary(),
            "mcp_servers": ",".join(
                f"{item.server}:{'+'.join(item.tools)}" for item in self.mcp_servers
            ),
        }


@dataclass(frozen=True)
class AnchorReport:
    """The verdict on one rendered prompt, as a value that can be logged."""

    present: tuple[str, ...]
    missing: tuple[str, ...]
    forbidden_hits: tuple[str, ...]
    tool_names: tuple[str, ...]
    face_matches: bool

    @property
    def ok(self) -> bool:
        return not self.missing and not self.forbidden_hits and self.face_matches


@dataclass(frozen=True)
class Assembly:
    """The observable result of assembling one profile.

    The agent is an ordinary `Agent`. The rest is kept so a demo, a test
    or a deployment can inspect what the configuration actually built
    without reaching into private attributes of the loop.
    """

    profile: Profile
    agent: Agent
    registry: ToolRegistry
    manifest: Manifest
    system_body: str
    anchors: AnchorReport
    connector: Connector
    face: ToolFaceReport | None = None
    ledger: GroundingLedger | None = None

    def tool_names(self) -> tuple[str, ...]:
        return tuple(spec.name for spec in self.registry.specs())

    def result_sheets(self) -> tuple[object, ...]:
        """The structured result sets this assembly's session produced.

        A host that answers over a protocol — a service, a test — reads
        tables here instead of parsing the rendered tool text: the
        numbers the model read and the numbers the verifier checked come
        from the same sheets, so a reported table cannot drift from the
        checked one."""
        return self.ledger.sheets if self.ledger is not None else ()

    def dimensions(self) -> dict[str, str]:
        return self.profile.dimensions()

    def rows_for(self, sql: str) -> tuple[tuple[object, ...], ...]:
        """Execution truth through the same read-only path the tools use."""
        return run_rows(self.connector, sql).rows


@dataclass(frozen=True)
class ProfileTask:
    qid: str
    profile: str
    question: str
    tool: str
    models: tuple[str, ...]
    sql: str
    golden_sql: str
    note: str


@dataclass(frozen=True)
class TaskVerdict:
    qid: str
    profile: str
    tool_in_face: bool
    models_visible: bool
    verdict: Verdict | None
    error: str = ""
    rows: int = 0

    @property
    def ok(self) -> bool:
        return (
            self.tool_in_face
            and self.models_visible
            and self.verdict is not None
            and self.verdict.ok
        )

    def render(self) -> str:
        state = self.verdict.reason if self.verdict is not None else self.error
        return (
            f"  {self.profile:<9} {self.qid:<4} tool={self.tool_in_face} "
            f"visible={self.models_visible} rows={self.rows} "
            f"verdict={state} ok={str(self.ok).lower()}"
        )


# ---------------------------------------------------------------------------
# Strict loading
# ---------------------------------------------------------------------------


def _reject_unknown(
    record: Mapping[str, object], allowed: frozenset[str], where: str
) -> None:
    unknown = set(record) - allowed
    if unknown:
        raise ProfileError(
            "unknown_keys",
            f"{where} 含未登记字段 {sorted(unknown)}",
            "删除或改正字段名；Profile 装载不忽略未知键，"
            "被忽略的键等价于一个宽松默认值",
        )


def _string(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProfileError(
            "bad_string", f"{where} 需要非空字符串", "在配置文件里填写该字段的文本"
        )
    return value


def _strings(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ProfileError(
            "bad_list", f"{where} 需要字符串列表", "把该字段写成 YAML 列表，例如 [a, b]"
        )
    names = tuple(value)
    if len(set(names)) != len(names):
        raise ProfileError(
            "duplicate_name",
            f"{where} 有重复项",
            "删除重复项；重名会让裁剪指向不确定的对象",
        )
    return names


def _rules_from(value: object, where: str, base: Path) -> tuple[str, ...]:
    """Load business rule files named relative to the profiles file.

    Rules are reviewed markdown, not inline prompt text: several shapes
    can name the same file, and a rule edit is visible as a data diff.
    A missing file or a path escaping the config directory fails at load
    time — silently skipping one would leave the shape without a rule
    its author believed it declared.
    """
    paths = _strings(value, where)
    texts: list[str] = []
    for name in paths:
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts:
            raise ProfileError(
                "rules_escape",
                f"{where} 含越界路径 {name!r}",
                "规则文件用相对 profiles.yaml 的路径；不要写绝对路径或 ..",
            )
        source = base / relative
        if not source.is_file():
            raise ProfileError(
                "rules_missing",
                f"{where} 引用的规则文件不存在：{source}",
                "在 profile 同级目录补上该文件，或从 rules 里移除该路径",
            )
        text = source.read_text(encoding="utf-8").strip()
        if not text:
            raise ProfileError(
                "rules_empty", f"{where} 引用的规则文件为空：{source}", "写入规则正文"
            )
        texts.append(text)
    return tuple(texts)


def _system_prompt_from(record: object, where: str, base: Path) -> SystemPromptFace:
    if not isinstance(record, Mapping):
        raise ProfileError("bad_mapping", f"{where} 需要映射", "写成键值映射")
    _reject_unknown(record, _SYSTEM_KEYS, where)
    intent = record.get("output_intent", "answer")
    if intent not in OUTPUT_INTENTS:
        raise ProfileError(
            "unknown_output_intent",
            f"{where}.output_intent 取值 {intent!r} 未登记",
            f"从 {', '.join(OUTPUT_INTENTS)} 中选择",
        )
    return SystemPromptFace(
        persona=str(record.get("persona", "") or ""),
        addenda=str(record.get("addenda", "") or ""),
        suppress=_strings(record.get("suppress", []), f"{where}.suppress"),
        rules=_rules_from(record.get("rules", []), f"{where}.rules", base),
        output_intent=intent,  # type: ignore[arg-type]
    )


def _subset_from(record: object, where: str) -> ManifestSubset:
    if not isinstance(record, Mapping):
        raise ProfileError("bad_mapping", f"{where} 需要映射", "写成键值映射")
    _reject_unknown(record, _SUBSET_KEYS, where)
    whole = record.get("all", False)
    if not isinstance(whole, bool):
        raise ProfileError("bad_bool", f"{where}.all 需要布尔值", "写成 true 或 false")
    if whole and any(field in record for field in SUBSET_FIELDS):
        raise ProfileError(
            "subset_conflict",
            f"{where} 同时声明 all=true 与逐类名单",
            "两者取一：全量用 all: true，子集只写要保留的名单",
        )
    fields: dict[str, tuple[str, ...] | None] = {}
    for field in SUBSET_FIELDS:
        value = record.get(field)
        fields[field] = None if value is None else _strings(value, f"{where}.{field}")
    return ManifestSubset(**fields, all=whole)  # type: ignore[arg-type]


def _budget_from(record: object, where: str) -> Budget:
    if not isinstance(record, Mapping):
        raise ProfileError("bad_mapping", f"{where} 需要映射", "写成键值映射")
    _reject_unknown(record, _BUDGET_KEYS, where)
    missing = _BUDGET_KEYS - set(record)
    if missing:
        raise ProfileError(
            "missing_budget_dimension",
            f"{where} 缺少预算维度 {sorted(missing)}",
            "预算画像必须写全四维；缺省会悄悄退回一个不属于该形态的默认值",
        )
    values: dict[str, float] = {}
    for key in sorted(_BUDGET_KEYS):
        value = record[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ProfileError(
                "bad_budget_value",
                f"{where}.{key} 需要正数",
                "轮数、token、工具调用与墙钟上限都必须是正数；bool 不算数值",
            )
        values[key] = value
    return Budget(
        max_turns=int(values["max_turns"]),
        max_tokens=int(values["max_tokens"]),
        max_tool_calls=int(values["max_tool_calls"]),
        wall_clock_s=float(values["wall_clock_s"]),
    )


def _governance_from(record: object, where: str) -> GovernanceFace:
    if not isinstance(record, Mapping):
        raise ProfileError("bad_mapping", f"{where} 需要映射", "写成键值映射")
    _reject_unknown(record, _GOVERNANCE_KEYS, where)
    subject = _string(record.get("subject"), f"{where}.subject")
    approval = _strings(record.get("approval_rules", []), f"{where}.approval_rules")
    refusal = _strings(record.get("refusal_rules", []), f"{where}.refusal_rules")
    exits = _strings(record.get("redaction_exits", []), f"{where}.redaction_exits")
    outside = set(exits) - set(EXIT_KINDS)
    if outside:
        raise ProfileError(
            "unknown_exit",
            f"{where}.redaction_exits 含未登记出口 {sorted(outside)}",
            f"从 {', '.join(EXIT_KINDS)} 中选择",
        )
    allow_raw = record.get("allow_raw", False)
    if not isinstance(allow_raw, bool):
        raise ProfileError(
            "bad_bool", f"{where}.allow_raw 需要布尔值", "写成 true 或 false"
        )
    return GovernanceFace(subject, approval, refusal, exits, allow_raw)


def _mcp_from(record: object, where: str) -> tuple[MCPServerBinding, ...]:
    if record is None:
        return ()
    if not isinstance(record, list):
        raise ProfileError(
            "bad_mcp_servers",
            f"{where} 需要列表",
            "每个声明写成 {server: <名字>, tools: [...]}",
        )
    try:
        bindings = tuple(
            MCPServerBinding.from_dict(item, f"{where}[{i}]")
            for i, item in enumerate(record)
        )
    except ToolFaceError as exc:
        raise ProfileError(
            exc.kind, exc.message, exc.hint, details=exc.details
        ) from exc
    seen: set[str] = set()
    for binding in bindings:
        if binding.server in seen:
            raise ProfileError(
                "duplicate_mcp_server",
                f"{where} 里 {binding.server} 声明了两次",
                "一个 server 只声明一次；重复会让白名单取哪一个变得不确定",
            )
        seen.add(binding.server)
    return bindings


def _profile_from(name: str, record: object, base: Path) -> Profile:
    where = f"profiles.{name}"
    if not isinstance(record, Mapping):
        raise ProfileError("bad_mapping", f"{where} 需要映射", "写成键值映射")
    _reject_unknown(record, _PROFILE_KEYS, where)
    declared = _string(record.get("name"), f"{where}.name")
    if declared != name:
        raise ProfileError(
            "name_mismatch",
            f"{where}.name 是 {declared!r}，与键名 {name!r} 不一致",
            "让 name 与键名一致；两处不一致会让查找与日志指向不同形态",
        )
    tools = _strings(record.get("tools"), f"{where}.tools")
    mcp_servers = _mcp_from(record.get("mcp_servers"), f"{where}.mcp_servers")
    # External names are dynamic, so the whitelist is built from the
    # declared bindings rather than a static constant. A name that is
    # neither static nor declared is refused at load time — exactly the
    # rule that made ch28's face unable to reach these tools.
    allowed_external = {
        f"mcp__{binding.server}__{tool}"
        for binding in mcp_servers
        for tool in binding.tools
    }
    unknown_tools = set(tools) - KNOWN_TOOLS - allowed_external
    if unknown_tools:
        raise ProfileError(
            "unknown_tool",
            f"{where}.tools 含未登记工具 {sorted(unknown_tools)}",
            f"静态工具从 {', '.join(sorted(KNOWN_TOOLS))} 中选择；"
            "外部工具写成 mcp__<server>__<tool> 且须在 mcp_servers 里声明",
        )
    governance = _governance_from(record.get("governance"), f"{where}.governance")
    if "run_sql" in tools and not governance.allow_raw:
        raise ProfileError(
            "raw_not_allowed",
            f"{where} 在 allow_raw=false 时把 run_sql 放进工具面",
            "先在该形态的 governance 里显式开启 allow_raw，或从工具面移除 run_sql",
        )
    for key in ("system_prompt", "manifest_subset", "budget_default"):
        if key not in record:
            raise ProfileError(
                "missing_surface",
                f"{where} 缺少配置面 {key}",
                "五个配置面必须各自写明；缺省不隐含全量，缺省是未声明",
            )
    return Profile(
        name=name,
        tools=tools,
        system_prompt=_system_prompt_from(
            record["system_prompt"], f"{where}.system_prompt", base
        ),
        manifest_subset=_subset_from(
            record["manifest_subset"], f"{where}.manifest_subset"
        ),
        budget_default=_budget_from(
            record["budget_default"], f"{where}.budget_default"
        ),
        governance=governance,
        mcp_servers=mcp_servers,
        note=str(record.get("note", "") or ""),
    )


def load_profiles(path: Path | None = None) -> Mapping[str, Profile]:
    """Strict load. An unknown key, a missing surface, a bad budget or a
    tool the runtime does not have all fail here, before any registry is
    built. A profile is reviewed data: a silently dropped field is a
    shape its author never wrote."""
    source = path or DEFAULT_PROFILES
    raw = yaml.safe_load(source.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ProfileError(
            "bad_root", f"{source.name} 顶层需要映射", "把配置文件写成键值映射"
        )
    _reject_unknown(raw, frozenset({"schema_version", "profiles"}), source.name)
    if raw.get("schema_version") not in SUPPORTED_PROFILE_SCHEMAS:
        raise ProfileError(
            "schema_version",
            f"{source.name} 的 schema_version 是 {raw.get('schema_version')!r}",
            f"本实现读取版本 {SUPPORTED_PROFILE_SCHEMAS}；"
            "schema 1 是 ch28 的五面文件，schema 2 增加 mcp_servers",
        )
    records = raw.get("profiles")
    if not isinstance(records, Mapping):
        raise ProfileError(
            "bad_profiles", f"{source.name}.profiles 需要映射", "每个键是一个形态名"
        )
    profiles = {
        str(name): _profile_from(str(name), record, source.parent)
        for name, record in records.items()
    }
    # A shape may narrow a server's approved tool list but never widen
    # it. The approved list comes from the MCP connection config, which
    # is a separate reviewed file; a profile cannot grant itself a tool
    # the connection refuses to expose.
    allowlists = load_server_allowlists(MCP_CONFIG) if MCP_CONFIG.is_file() else {}
    for name, profile in profiles.items():
        for binding in profile.mcp_servers:
            if binding.server not in allowlists:
                raise ProfileError(
                    "unknown_mcp_server",
                    f"profiles.{name} 声明了未配置的 server {binding.server!r}",
                    "在 agentdatum/mcp_servers.json 里登记并批准该 server",
                )
            extra = set(binding.tools) - allowlists[binding.server]
            if extra:
                raise ProfileError(
                    "mcp_tool_not_approved",
                    f"profiles.{name}.{binding.server} 放宽了允许名单 {sorted(extra)}",
                    "形态只能收窄 server 的 allowed_tools，不能自己批准新工具",
                )
    return MappingProxyType(profiles)


# ---------------------------------------------------------------------------
# The two assembly-time gates
# ---------------------------------------------------------------------------


def _query_ids() -> frozenset[str]:
    """The verified-query pool a view's query_ref must resolve against."""
    return frozenset(
        json.loads(line)["qid"]
        for line in GOLDEN_QUESTIONS.read_text(encoding="utf-8").splitlines()
        if line.strip()
    )


def subset_manifest(
    manifest: Manifest,
    subset: ManifestSubset,
    *,
    connector: Connector,
) -> Manifest:
    """Cut the contract, then validate the smaller contract exactly once.

    A cut is not a permission predicate bolted onto a query. It produces
    a smaller Manifest that every downstream mechanism consumes unchanged:
    the compiler cannot bind a removed model, the policy gate cannot name
    a removed column, and get_schema does not advertise either. References
    from a retained metric, relationship, policy or caliber into a removed
    model therefore surface here as violations, not as an empty result
    at query time.
    """
    if subset.is_full:
        return manifest
    # A caliber is keyed by `term`, every other component by `name`. The
    # difference is part of the contract's own type shape, not a special
    # case of the cutter.
    key_fields = {"calibers": "term"}
    fields: dict[str, tuple] = {}
    for field in SUBSET_FIELDS:
        names = subset.names(field)
        entries = getattr(manifest, field)
        if names is None:
            fields[field] = entries
            continue
        key = key_fields.get(field, "name")
        by_name = {getattr(entry, key): entry for entry in entries}
        unknown = set(names) - set(by_name)
        if unknown:
            raise ProfileError(
                "subset_unknown_name",
                f"manifest_subset.{field} 含契约里没有的名字 {sorted(unknown)}",
                "改成 ch24.manifest.yaml 里已声明的名字；裁剪名单不是新声明",
            )
        fields[field] = tuple(by_name[name] for name in names)
    cut = replace(manifest, **fields)

    violations = validate_manifest(
        cut, catalog=connector.catalog(), query_ids=_query_ids()
    )
    details = [f"{item.path}: {item.problem} | 修法：{item.fix}" for item in violations]
    details.extend(f"policy: {problem}" for problem in validate_policies(cut))
    if details:
        raise ProfileError(
            "subset_broken",
            f"裁剪后的契约有 {len(details)} 处引用断链",
            "同时裁剪指向被删模型的指标、关系、视图、策略与口径；不要让它们悬空",
            details=tuple(details),
        )
    return cut


def render_system_body(
    face: SystemPromptFace,
    tools: Sequence[str] | None = None,
    skill_listing_text: str | None = None,
) -> str:
    """Compose the persona, the mechanism body and the runtime anchors.

    Workflow lines are derived from the declared tool face: a profile
    that hides `semantic_sql_query` no longer has to suppress its steps
    by hand — the steps simply aren't rendered. `suppress` still walks
    only non-anchor lines of SYSTEM_BODY for custom wording, and an
    attempt to remove an anchored line is refused here rather than
    silently losing the discipline. Runtime anchors are appended after
    this walk, so they are unreachable from `suppress`.

    `skill_listing_text` carries the skill library's name-and-purpose
    index for a face that names use_skill: the listing is the only
    place the model sees which skills exist, so a face without the
    listing would have a tool it can never call correctly.
    """
    derived: set[str] = set()
    if tools is not None:
        declared = set(tools)
        for tool, lines in WORKFLOW_LINES:
            if tool not in declared:
                derived.update(lines)
    kept: list[str] = []
    for line in SYSTEM_BODY.splitlines():
        anchored = any(anchor.text in line for anchor in BEHAVIOR_ANCHORS)
        if line in face.suppress and anchored:
            raise ProfileError(
                "anchor_removed",
                "suppress 试图删除带行为锚点的机制提示",
                "锚点句只可微调措辞，不可删除；把该行从 suppress 移除",
            )
        if line in face.suppress or line in derived:
            continue
        kept.append(line)

    sections: list[str] = []
    if face.persona.strip():
        sections.append(face.persona.strip())
    sections.append("\n".join(kept))
    if skill_listing_text:
        sections.append(skill_listing_text)
    sections.append("\n".join(anchor.text + "。" for anchor in RUNTIME_ANCHORS))
    if face.addenda.strip():
        sections.append(face.addenda.strip())
    # Rules are the last thing the model reads before the brief: they are
    # declared as overrides of the mechanism defaults above, so they must
    # not be reachable by suppress and must survive every tool cut.
    if face.rules:
        sections.append("项目规则（覆盖默认口径）：\n" + "\n\n".join(face.rules))
    return "\n\n".join(sections)


def validate_anchors(
    body: str, specs: Sequence[ToolSpec], expected: Sequence[str]
) -> AnchorReport:
    """Assertions on the rendered prompt, not on the intent of its author.

    The tool-list check is what keeps the prompt honest after a cut: a
    profile that hides semantic_sql_query must not keep telling the model
    to call it, and a profile that names a quality probe must advertise
    it. system_prompt() derives that list from the same registry the
    loop dispatches against, so the two cannot disagree by construction;
    the assertion makes the property visible in CI.
    """
    full = system_prompt(list(specs), body=body)
    present = tuple(anchor.name for anchor in ALL_ANCHORS if anchor.text in body)
    missing = tuple(anchor.name for anchor in ALL_ANCHORS if anchor.text not in body)
    hits = tuple(phrase for phrase in FORBIDDEN_PHRASES if phrase in body)
    names = tuple(spec.name for spec in specs)
    # The reverse direction matters as much as the forward one. A shape
    # that hides semantic_sql_query must also stop telling the model to
    # call it; a prompt that advertises an absent tool is a drift the
    # loop would otherwise discover as a wasted turn.
    mentioned = {name for name in KNOWN_TOOLS if name in body}
    face_matches = (
        tuple(names) == tuple(expected)
        and all(f"- {name}:" in full for name in names)
        and mentioned <= set(names)
    )
    return AnchorReport(present, missing, hits, names, face_matches)


# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------


# Dense-only hits sit in the hybrid retriever's lower band: enough to
# survive a question with no lexical match, low enough not to outrank
# one that names the model. Unrelated questions stay under 0.15 cosine.
SCHEMA_DENSE_FLOOR = 0.24


def _context_builder_for(cut: Manifest) -> ContextBuilder:
    """Per-model schema blocks over the cut contract — the retrieval pool.

    The keywords are the join signal, and they are model-LOCAL: name,
    column names, column notes, and only the metrics whose expressions
    reference this model. Rendering the whole schema block (shared
    header, every metric, every relationship) would put the same
    vocabulary in every model's pool — BM25's length normalization then
    favors the shortest block on any metric word, and 薪资 would rank
    products above hr_salary. Glossary stays empty until a contract
    ships structured terms; the caliber notes already ride inside
    their model's block.

    Both retrievers run when the embedding extra is present: lexical
    hits rank first, dense-only hits follow in a lower band. Without
    the extra (or on a platform where torch cannot load) BM25 is all
    there is, and that is still a complete retriever.
    """
    from agentdatum.context import tokenize

    catalog = {m.name: semantic_schema_text(cut, [m.name]) for m in cut.models}
    keywords = {}
    for model in cut.models:
        local = model.name
        for column in model.columns:
            local += f" {column.name} {column.note}"
        for metric in cut.metrics:
            if f"{model.name}." in metric.expression:
                local += f" {metric.name} {metric.expression}"
        keywords[model.name] = set(tokenize(local))
    embedding = _embedding_retriever_if_available()
    retriever = (
        HybridRetriever(BM25Retriever(), embedding, dense_floor=SCHEMA_DENSE_FLOOR)
        if embedding is not None
        else BM25Retriever()
    )
    return ContextBuilder(
        catalog=catalog,
        glossary={},
        synonyms={},
        table_keywords=keywords,
        retriever=retriever,
    )


def assemble_bundle(
    profile: Profile,
    *,
    connector: Connector,
    model: AgentModel,
    store: SessionStore,
    manifest: Manifest,
    governance_policy: GovernancePolicy | None = None,
    grounding_enabled: bool = True,
    planner: Planner | None = None,
    router: TaskRouter | None = None,
    mcp_clients: Mapping[str, object] | None = None,
    principal: PrincipalBinding | None = None,
    subject_name: str | None = None,
    table_docs: dict[str, str] | None = None,
    retry_policy: RetryPolicy | None = None,
) -> Assembly:
    """One profile in, one fully assembled shape out.

    Order matters. The manifest is cut and validated before any tool is
    bound, so every closure in the registry captures the same smaller
    contract. Then the full face is built in four steps — base tools,
    quality probes, in-process capabilities, declared MCP servers — and
    cut down by name. The prompt and the tool-face report are checked
    against exactly that cut face. Only then is an ordinary Agent built.

    `mcp_clients` is injected by the host. A profile that declares a
    server without a client is refused rather than silently running
    without it; an in-process client is enough for demos and tests, and
    `discovery.connect_all` supplies real ones in production.

    `principal` closes the identity chain the audit has wanted since
    ch26: the actor named there was whoever assembled the agent. A
    service knows better — it verified a token — and passes the verified
    actor in, so an audit row names the person, not the process.

    `subject_name` rebinds the policy subject the same way. The profile
    declares the subject its demos ran under; a verified caller brings
    its own, and the compiled lanes read it at call time. An unverified
    caller would have no way to reach this parameter — that is the
    point of putting it here rather than in a tool argument.

    `grounding_enabled=False` keeps the ledger (so result sheets and
    tables still reach the host) but turns off the answer-boundary
    number check. It is a deployment switch for trying the service,
    not a per-request escape hatch from fabrication.

    `table_docs` is the physical face's catalog for a caller whose
    database is not the built-in Southwind fixture. The semantic face
    comes from the manifest; without this the physical face would keep
    describing a different database than the one bound to `connector`.
    """
    cut = subset_manifest(manifest, profile.manifest_subset, connector=connector)

    subjects = SubjectContext()
    subjects.bind(Subject(subject_name or profile.governance.subject))
    # The sheets still feed the browser's charts with the gate off; only
    # the model-facing claim labels follow the switch.
    ledger = GroundingLedger(claim_slots_enabled=grounding_enabled)

    gate: ApprovalGate | None = None
    refusal: RefusalPolicy | None = None
    redaction: EnforcedRedaction | None = None
    if governance_policy is not None:
        face = profile.governance
        known_approval = {rule.name: rule for rule in governance_policy.approval_rules}
        known_refusal = {rule.name: rule for rule in governance_policy.refusal_rules}
        missing = (set(face.approval_rules) - set(known_approval)) | (
            set(face.refusal_rules) - set(known_refusal)
        )
        if missing:
            raise ProfileError(
                "unknown_governance_rule",
                f"governance 引用了策略文件里没有的规则 {sorted(missing)}",
                "对照 ch26.governance.yaml 的规则名；治理面只挑选已评审的规则，不新增",
            )
        if face.approval_rules:
            narrowed = replace(
                governance_policy,
                approval_rules=tuple(
                    known_approval[name] for name in face.approval_rules
                ),
            )
            gate = ApprovalGate(narrowed)
        if face.refusal_rules:
            refusal = RefusalPolicy(
                [known_refusal[name] for name in face.refusal_rules]
            )
        if face.redaction_exits:
            redaction = EnforcedRedaction.from_manifest(cut, governance_policy)

    # One builder, two faces: the Agent reads it for the per-question
    # brief, and search_models reads it for on-demand linking. The same
    # index serves both, so a tool answer and an injected brief cannot
    # disagree about what the contract contains.
    builder = _context_builder_for(cut)
    full = default_registry(
        connector,
        manifest=cut,
        subjects=subjects,
        ledger=ledger,
        allow_raw=profile.governance.allow_raw,
        gate=gate,
        builder=builder,
        table_docs=table_docs,
    )
    register_quality_tools(full, connector, cut, profile.tools, ledger)
    spawner = attach_inprocess(
        full,
        model,
        store,
        allow_raw=profile.governance.allow_raw,
        child_names=child_face_names(profile, allow_raw=profile.governance.allow_raw),
        sub_budget=_sub_budget(profile),
    )
    try:
        mount_declared(full, profile.mcp_servers, mcp_clients)
    except ToolFaceError as exc:
        raise ProfileError(
            exc.kind, exc.message, exc.hint, details=exc.details
        ) from exc
    registry = full.subset(profile.tools)
    face = validate_tool_face(registry, profile, spawner=spawner)
    if not face.ok:
        raise ProfileError(
            "tool_face_mismatch",
            f"形态 {profile.name} 的工具面与声明不一致（{len(face.violations)} 处）",
            "让工具名单、实际注册、来源登记与子 Agent 面来自同一次装配",
            details=face.violations,
        )

    skill_text: str | None = None
    if "use_skill" in profile.tools:
        from agentdatum.skills import load_skills, skill_listing

        skill_text = skill_listing(
            load_skills(Path(__file__).resolve().parent / "skills")
        )
    body = render_system_body(
        profile.system_prompt, tools=profile.tools, skill_listing_text=skill_text
    )
    anchors = validate_anchors(body, registry.specs(), profile.tools)
    if not anchors.ok:
        raise ProfileError(
            "anchor_violation",
            f"形态 {profile.name} 的渲染提示未通过行为锚点校验",
            "恢复锚点句与软措辞禁令，并让 system_prompt 的工具说明来自同一注册表",
            details=(
                f"missing={list(anchors.missing)}",
                f"forbidden={list(anchors.forbidden_hits)}",
                f"face_matches={anchors.face_matches}",
            ),
        )

    agent = Agent(
        model,
        registry,
        store,
        budget=profile.budget_default,
        system_body=body,
        subjects=subjects,
        clarifier=Clarifier(cut),
        ledger=ledger,
        grounding_enabled=grounding_enabled,
        planner=planner,
        router=router,
        builder=builder,
        gate=gate,
        principal=principal,
        redaction=redaction,
        refusal=refusal,
        retry_policy=retry_policy,
    )
    return Assembly(
        profile, agent, registry, cut, body, anchors, connector, face, ledger
    )


def _sub_budget(profile: Profile) -> Budget:
    """A child may spend less than its parent, never more. Deriving the
    ceiling from the shape's own budget keeps the composition closed
    under a profile edit: tightening a shape tightens every sub it
    spawns."""
    parent = profile.budget_default
    return replace(
        parent,
        max_turns=min(parent.max_turns, 8),
        max_tokens=min(parent.max_tokens, 40_000),
        max_tool_calls=min(parent.max_tool_calls, 8),
        wall_clock_s=min(parent.wall_clock_s, 60.0),
    )


def assemble(profile: Profile, **kwargs: object) -> Agent:
    """The host-facing entry point: a configuration produces an Agent.

    Hosts that need the five surfaces for a diff or an audit call
    assemble_bundle instead; both paths build the same instance.
    """
    return assemble_bundle(profile, **kwargs).agent  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Task truth track
# ---------------------------------------------------------------------------


def read_tasks(path: Path | None = None) -> tuple[ProfileTask, ...]:
    """Read the three representative tasks. The case file is authored
    and labelled as such: it carries no claim about model behaviour."""
    source = path or DEFAULT_TASKS
    tasks: list[ProfileTask] = []
    for line in source.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        tasks.append(
            ProfileTask(
                qid=str(record["qid"]),
                profile=str(record["profile"]),
                question=str(record["question"]),
                tool=str(record["tool"]),
                models=tuple(record["models"]),
                sql=str(record["sql"]),
                golden_sql=str(record["golden_sql"]),
                note=str(record.get("note", "")),
            )
        )
    return tuple(tasks)


def run_task(assembly: Assembly, task: ProfileTask) -> TaskVerdict:
    """Judge one task on one assembled shape by execution truth.

    Three checks, in order: the named tool exists on this profile's face;
    every model the statement touches is visible in this profile's
    contract; and the statement's row multiset equals an independently
    written golden's. The last comparison is the ch03 rule, unchanged.
    A cut that hides a model stops before executing, so a shape cannot
    pass a task by reading something it was not allowed to name.
    """
    tool_in_face = task.tool in assembly.tool_names()
    visible = {model.name for model in assembly.manifest.models}
    models_visible = set(task.models) <= visible
    if not tool_in_face or not models_visible:
        return TaskVerdict(
            task.qid,
            assembly.profile.name,
            tool_in_face,
            models_visible,
            None,
            error="outside_profile_face",
        )
    try:
        rows = assembly.rows_for(task.sql)
        golden = assembly.rows_for(task.golden_sql)
    except ManifestError as exc:  # a read-only guard or backend refusal
        return TaskVerdict(
            task.qid,
            assembly.profile.name,
            tool_in_face,
            models_visible,
            None,
            error=f"execution_error: {exc}",
        )
    return TaskVerdict(
        task.qid,
        assembly.profile.name,
        tool_in_face,
        models_visible,
        equivalent(list(rows), list(golden)),
        rows=len(rows),
    )


__all__ = [
    "ALL_ANCHORS",
    "BEHAVIOR_ANCHORS",
    "DEFAULT_GOVERNANCE",
    "DEFAULT_PROFILES",
    "DEFAULT_TASKS",
    "FORBIDDEN_PHRASES",
    "KNOWN_TOOLS",
    "OUTPUT_INTENTS",
    "PROFILE_NAMES",
    "RUNTIME_ANCHORS",
    "AnchorReport",
    "Assembly",
    "BehaviorAnchor",
    "GovernanceFace",
    "ManifestSubset",
    "Profile",
    "ProfileError",
    "ProfileTask",
    "SystemPromptFace",
    "TaskVerdict",
    "assemble",
    "assemble_bundle",
    "load_profiles",
    "read_tasks",
    "render_system_body",
    "run_task",
    "subset_manifest",
    "validate_anchors",
]

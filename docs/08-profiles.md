# Profile 体系

profile 是数据 Agent 的形态声明：一个运行时（[Agent 设计](07-agent-design.md)）通过不同的 profile 装配出能力、边界与输出形态各异的多个 Agent。profile 是 YAML 数据，不是代码分支——改动以 diff 可见，装配期严格校验。

## 配置面

profile 文件（默认 `fixtures/semantic/ch29.profiles.yaml`，`schema_version: 2`）中每个形态声明六个面：

| 面 | 字段 | 语义 |
| --- | --- | --- |
| 工具面 | `tools` | 本形态暴露的工具清单：内置工具名，或外部 MCP 工具名 `mcp__<server>__<tool>` |
| 外部服务 | `mcp_servers` | 本形态可见的 MCP 服务与各服务允许暴露的工具；只能收窄已评审清单，不能放宽 |
| 提示词 | `system_prompt` | `persona` / `addenda` / `rules` / `suppress` / `output_intent` |
| 契约可见性 | `manifest_subset` | 可见的语义模型、指标、关系、视图与口径子集 |
| 预算 | `budget_default` | `max_turns` / `max_tokens` / `max_tool_calls` / `wall_clock_s`，四项必须全部显式声明 |
| 治理 | `governance` | 主体、审批规则、拒绝规则、脱敏出口、是否允许 raw SQL |

装配入口是 `profiles.py` 的 `assemble_bundle`：按顺序裁剪 manifest、绑定 subject、组装工具注册表、校验工具面与提示词锚点，最后创建 `Agent`。任何一处校验失败都在装配期报错，不存在「第一次请求才发现配置坏了」的路径。

## 内置形态

仓库内置三个 profile（`fixtures/semantic/ch29.profiles.yaml`），展示同一运行时装配出的三种边界：

| | analyst | reporter | auditor |
| --- | --- | --- | --- |
| 定位 | 全量分析形态 | 报表形态 | 质检形态 |
| 工具面 | `get_schema`、`search_models`、`compile_query`、`semantic_query`、`semantic_sql_query`、`dispatch_subagents`、`use_skill`、`mcp__southwind__get_schema` | `get_schema`、`semantic_query` | `get_schema`、`semantic_query`、`semantic_sql_query` + 三个质检工具（`null_rate` / `enum_drift` / `primary_key_uniqueness`） |
| 契约可见性 | `all: true` | 裁剪：不见明细表 `order_items` / `events`，依赖它们的指标、关系、视图与口径同时裁掉 | `all: true` |
| 预算（turns / tokens / tool_calls / wall_clock_s） | 12 / 48000 / 24 / 300 | 8 / 16000 / 12 / 120 | 10 / 48000 / 32 / 300 |
| 主体（subject） | `admin` | `reporter_bot` | `admin` |
| 输出意图（output_intent） | `answer` | `chart` | `quality_report` |

reporter 形态展示了裁剪的联动要求：去掉一张明细表，就必须同时裁掉依赖它的指标、关系、视图与口径，否则装配期报引用断链。

## system_prompt 面

- `persona`：角色人设，整段注入；
- `addenda`：形态级补充指令（如 reporter 的图表围栏格式约定）；
- `rules`：引用与 profile 文件同级的规则 markdown（如 `contracts/bird/rules/minimal_projection.md`），作为项目级口径注入；
- `suppress`：按整行原文屏蔽默认系统提示中的行。携带行为锚点的行不可屏蔽——运行时锚点由装配器追加，从机制上不可触达；
- `output_intent`：输出意图（`answer` / `chart` / `quality_report`），前端与下游据此选择渲染方式。

工作流指引按工具面自动派生：某工具不在 `tools` 里，它的提示行自动消失（reporter 屏蔽 `semantic_sql_query` 相关行即是此机制的显式用例）。这意味着隐藏工具不会留下「调用已隐藏工具」的失效指令，无需人工维护提示词与工具清单的一致性。

## governance 面

- `subject`：本形态的主体名，必须与凭据验证出的 subject 匹配；未声明的主体在入口即被拒绝（见 `server.py` 的 `Rig._known_subjects`）；
- `approval_rules` / `refusal_rules`：只能引用治理策略文件（默认 `fixtures/semantic/ch26.governance.yaml`）中已声明的规则，不能在此新声明——规则的增删走治理策略的评审流程；
- `redaction_exits`：脱敏出口清单（`answer` / `trace` / `audit`），声明哪些输出通道经过脱敏；
- `allow_raw`：是否允许绕过契约视图访问物理表；内置形态全部为 `false`。

## 声明新 profile

1. 选择或新建 profiles 文件，`schema_version` 为 `2`；通过 `AGENTDATUM_PROFILES` 指定文件路径（默认 `fixtures/semantic/ch29.profiles.yaml`）；
2. 按上表填写六个面。约束：`tools` 只能引用运行时存在的工具；`budget_default` 四项缺一不可；`governance` 只能选用治理策略中已评审的规则；`manifest_subset` 裁剪不得产生断链；
3. 启动服务后 `GET /api/meta` 确认新形态已登记；
4. 以 `POST /ask` 的 `profile` 字段选择该形态，未登记的 profile 返回 404。

验证建议：为新形态编写装配测试（参照 `tests/` 中对 profile 的既有测试），在 CI 中锁定工具面与提示词渲染结果，防止后续改动静默漂移。

## 与语义契约的关系

契约（[语义契约编写指南](03-semantic-contracts.md)）声明「数据是什么、口径是什么」；profile 声明「哪个形态的 Agent、以什么能力、在什么边界内使用这些数据」。两者都是可评审 YAML，通过 `assemble_bundle` 在装配期合并且严格校验——这是「治理与口径是数据，不是代码」原则的完整落地。

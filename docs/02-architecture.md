# 架构与核心机制

本文描述 agentdatum 服务端的组成与各机制的实现方式。所有引用均对应仓库内的真实代码路径。

## 总体架构

```
web-console（Vue 3，独立部署）
    │  HTTP / SSE（X-API-Key 或 OIDC Bearer）
    ▼
agentdatum serve（FastAPI，server.py）
    │
    ├── Rig：进程级共享上下文（server.py）
    │     profiles / governance policy / manifest / session store
    │     state backend / idempotency store / 鉴权器 / 限流器
    │
    ├── /ask 请求装配（assemble_bundle，profiles.py）
    │     按 profile 装配工具面、系统提示、预算、治理面
    │
    ├── Agent（agent.py）：规划、工具调用循环、grounding
    │     │
    │     ├── 工具面：get_schema / semantic_query / semantic_sql_query / run_sql
    │     │
    │     └── 双执行通路（semantic/）
    │           ├── dflane.py   语义 SQL 通路（DataFusion binder）
    │           ├── dfview.py   政策推导的安全视图
    │           └── dryplan.py  执行前静态检查
    │
    ├── Connector（后端连接器）：唯一掌握数据存储位置的组件
    │
    ├── GovernancePolicy（governance.py）：审批 / 脱敏 / 拒绝
    │
    └── SessionStore + StateBackend（state.py）：事件日志与幂等
```

每个请求装配自己的 agent 与连接器；进程间共享的只有文件系统上的会话日志、state 后端与 fixture。一个 DuckDB 连接不跨并发回答复用，这是有意的隔离（见 `server.py` 中 `Rig` 的文档字符串）。

## 装配路径：profile 决定 Agent 的构成

`profiles.yaml` 声明若干 profile，每个 profile 包含四部分（见 `contracts/bird/profiles.yaml`；profile 体系的完整说明见 [Profile 体系](08-profiles.md)）：

- `tools`：本形态暴露的工具子集（如 `[get_schema, semantic_sql_query]`）；
- `system_prompt`：`persona` / `addenda` / `rules`（规则 markdown 文件）/ `suppress` / `output_intent`；
- `manifest_subset`：本形态可见的语义模型子集；
- `governance`：主体（subject）、审批规则、拒绝规则、脱敏例外规则（redaction_exits）、是否允许 raw SQL。

装配入口是 `profiles.py` 的 `assemble_bundle`。工具面的提示行按实际注册的工具自动派生：隐藏一个工具会同时移除它的工作流指引，不需要人工维护提示词与工具清单的一致性。

服务端启动时 `Rig` 加载 profiles、治理策略与语义 manifest；`/ask` 请求按 `body.profile` 选择形态，未登记的 profile 返回 404。

## 语义契约

契约是 YAML 文件（`contracts/`），声明数据资产的**语义层**：模型（表）、列、列的业务口径注记。详见[语义契约编写指南](03-semantic-contracts.md)。

编译入口在 `agentdatum/semantic/compile.py`：把契约中的指标、维度、过滤条件编译成与方言无关的 `LogicalPlan`。`IntentParser` 在编译前校验输入——指标、维度、模型引用必须都在契约中登记，未定义口径的提问会在这一步给出结构化的拒绝，而不是生成一条未定义口径的 SQL。

## 双执行通路

`agentdatum ask` 的查询面提供两条通路，由语义路由（`CostRouter`）按问题形态选择，也可用 `plan` 字段显式指定：

**通路一：`semantic_query`（结构化意图）**。模型提交结构化意图（指标、维度、过滤），服务端编译为 `LogicalPlan` 后执行。适合单指标、维度与受限过滤的简单查询；能表达的结构有限，但每一步均由编译器控制。

**通路二：`semantic_sql_query`（模型写 SQL）**。模型直接写 SQL，但表名只能使用契约模型名。实现见 `agentdatum/semantic/dflane.py`：解析由 DataFusion 的 parser、binder 与 analyzer 完成，天然支持 CTE、窗口函数、集合运算等复杂结构。五道检查介于模型自由与执行之间：

1. **目录只含契约生成的空壳与政策视图**（`dfview.py`）。每个契约模型注册为视图，其投影与 WHERE 子句由主体策略构建；物理表在视图建立后即从目录注销。受限主体无法「写出」访问被拒表或列的语句——这些名字不在目录中，binder 直接拒绝，不存在事后检查的遗漏。
2. **sqlglot 拒绝检查**：拒绝目录之外的表引用与一切非 SELECT 语句。
3. **DataFusion `SQLOptions`**：关闭 DDL / DML。
4. **导出签名**：resolved plan 的文本被记录为签名，回放必须匹配。审计者可以在计划文本中直接看到注入的行级谓词，无需依赖对规则遍历过程的信任。
5. **物理表白名单复审**：导出文本在交给后端连接器前再次检查物理表引用。

两条通路共享同一套视图定义，计算列的展开（如 `orders.amt / 100`）在两通路间保持一致。后端连接器（DuckDB / SQLite 均可执行）是唯一掌握行数据存储位置的组件——契约编译前端不打开任何数据源。

## dry-plan 检查

`agentdatum/semantic/dryplan.py` 的 `DryPlanner.check` 对拟执行的计划做执行前静态检查，输出结构化报告（`DryReport`：`ok` / `violations` / `render()` / `to_dict()`）。检查项包括：

- `_check_references`：引用解析（裸列、模型与列是否存在）；
- `_check_types`：类型与日期边界；
- `_check_relationships`：关系与连接合法性；
- `_check_permissions`：主体权限。

每条违例是 `Diagnosis`：`kind` / `check` / `rule`（稳定标识符，供修复循环按规则计数）/ `expected` / `observed` / `message` / `hint`（可执行的修正提示）。另附 `CostEstimate`（表、扫描行数量级、连接数、预估行数量级），它是提示性的预算警告，不是拒绝理由。

被 dry-plan 拒绝的计划不会到达连接器；拒绝事件（`dry_plan_failed`、`semantic_sql_rejected`）写入会话日志。

## 输出真值核对（grounding）

`agentdatum/agent.py` 的 grounding 机制约束结论数字的来源：

- 工具结果中的数值以槽位标签（`{c1}`、`{c2}`）呈现给模型；
- 系统提示要求结论中的数字**只能写成槽位引用**（`SLOT_CONCLUSION_LINE`），由服务端渲染为结果集中的真实数值；
- 共享锚点「不要自行相加、换算、取整或补写结果集里没有的数字」始终存在。

部署开关 `AGENTDATUM_GROUNDING=none`（或 `--grounding none`）会把结论行替换为允许直写数值的版本（`DIRECT_CONCLUSION_LINE`）；结果表仍然照常返回与记录。grounding 的核对结果以 `grounding_checked` / `grounding_failed` 事件入日志，未通过时会如实验为未通过。

## 治理关卡

治理面是三份 YAML 规则（见 `fixtures/semantic/ch26.governance.yaml`），由 `governance.py` 的 `GovernancePolicy.from_file` 严格解析——未知键、非法正则、非正 `ttl_s`、引用未声明审批人的规则都在装配时报错。

**approval（审批）**：`marker` 正则匹配渲染后的工具参数，同一工具是否需要审批取决于语句内容（例如含 `JOIN|UNION|OVER(` 的跨模型聚合须审批）。匹配到的调用产生 `ApprovalTicket`：票据 id 由调用指纹派生（可复现）、含 TTL 与审批人名单。`ApprovalGate.authorize` 的判定语义：

- 无规则命中 → `allow`；
- 有票据且已批准 → `allow`；
- 有票据被拒绝或已过期 → `deny`（过期即拒绝：窗口关闭后的批准不构成有效批准）;
- 其余 → `pending`。**等待人工审批是关卡的设计目的，因此缺失票据记录时返回 `pending` 而非 `deny`**。

审批请求以 `approval_requested` 事件入日志，`POST /sessions/{id}/approve` 以审批人凭据完成票据审批（`approval_granted` / `approval_denied`）。全部审批状态由事件流推导，可重放。

**redaction（脱敏）**：正则规则，`scope` 分 `value`（结果值）与 `credential`（凭据形态），命中替换为 `[REDACTED]` 或自定义替换文本。

**refusal（拒绝）**：提示词注入、数据外泄、凭据探测、写尝试、策略绕过五类。拒绝记录规则名，**不回显匹配文本**——将凭据回显进错误信息等同于二次泄漏。每条拒绝带 `reason` / `hint`（给用户的修正建议）/ `appeal`（申诉路径）。

`AGENTDATUM_GOVERNANCE=none` 是**部署侧开关**：完全不装配治理面（无审批规则、无拒绝规则、无脱敏例外规则），仅用于本地试用；它不是请求级的逃逸通道。

## 会话、事件日志与状态

`agentdatum/state.py` 的 `SessionStore` 把每个会话写为事件日志（默认 `var/server/sessions/`）：`session_started`、`message_added`、`retrieval`、`tool_call`、`sql`、`dry_plan_failed`、`policy_denied`、`approval_*`、`grounding_*`、`session_finished` 等事件依次追加。会话回放（`GET /sessions/{id}/events`）与实时流共用同一帧格式。

幂等由 `IdempotencyStore`（构建在 state 后端上）实现：相同 `Idempotency-Key` 重试返回**逐字节相同**的已记录 result 帧（回放事实放在 `Idempotency-Replayed` 响应头），不同请求体复用同一键返回 409。

state 后端用 `AGENTDATUM_STATE` 指定：`file:<path>`（默认，单机）或 `redis:<url>`（多实例，需 `uv sync --extra redis`）。未登记的后端规格在装配时报错。

## 公开基准

`agentdatum bench`（`agentdatum/bench.py`）在 BIRD dev 上以两组对照测执行准确率：raw 组（对照组，`get_schema` + `run_sql` 脚手架）与 semantic 组（实验组，契约 + dry-plan 检查）。semantic 组调用与客户部署相同的装配入口 `assemble_bundle`——评测测到的就是配置装配出的 Agent，不存在评测专用捷径。判定、LLM judge 复核与断点续跑的细节见 [README 的公开基准一节](../README.md#公开基准bird-dev)。

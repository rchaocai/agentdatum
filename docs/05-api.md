# API 参考

服务端对外接口的唯一约定。所有请求与响应均基于 HTTP；流式响应使用 SSE（`text/event-stream`）。前端（web-console）与 CLI 消费同一份契约。

## 通用约定

**鉴权**：凭据通过请求头传递，不使用 cookie。

- 开发模式：`X-API-Key: <key>`；
- 生产模式：`Authorization: Bearer <OIDC access token>`。

**幂等**：`POST` 请求可携带 `Idempotency-Key` 请求头。相同键与相同请求体指纹的重试返回**逐字节相同**的已记录 result 帧，响应头带 `Idempotency-Replayed: true`；相同键配不同请求体返回 `409`（`kind: idempotency_conflict`），首次请求仍在执行时响应体带 `in_flight: true`。

**限流**：令牌桶，默认 `rate_burst=20`、每秒补充 1。超限返回 `429`。

**CORS**：默认放行 `localhost:5173` / `127.0.0.1:5173`，允许 `GET/POST/OPTIONS`，放行 `Authorization`、`Content-Type`、`X-API-Key`、`Idempotency-Key`，暴露 `Idempotency-Replayed`。

**错误格式**：FastAPI 标准错误体（`detail` 字段）；业务性错误在 `detail` 中携带 `kind` 标识（如 `session_busy`）。

## 路由总表

| 方法与路径 | 用途 | 鉴权 |
| --- | --- | --- |
| `POST /ask` | 提问，SSE 流式应答 | 必需 |
| `POST /sessions/{id}/approve` | 以审批人凭据闭合治理票据 | 必需（审批人凭据） |
| `GET /sessions/{id}/events` | 回放会话事件日志 | 必需 |
| `GET /api/meta` | 装配元信息（profile / 指标 / 模型 / 主体 / 预算档位） | 必需 |
| `POST /api/compile` | 意图 → LogicalPlan 的只读编译视图 | 必需 |
| `POST /api/dryplan` | 对给定 SQL 的 dry-plan 检查视图 | 必需 |
| `POST /api/contract` | 契约视图：输出契约核对与双引擎行比对 | 必需 |
| `GET /api/replay` | trace 回放视图 | 必需 |
| `GET /healthz` | 存活探针 | 无 |
| `GET /readyz` | 就绪探针 | 无 |

## `POST /ask`

请求体（未知字段拒绝）：

```json
{
  "question": "按城市给出订单数与序号。",
  "profile": "analyst",
  "session_id": null,
  "answer": null,
  "qid": null,
  "tier": "auto",
  "context": "300k",
  "plan": "auto"
}
```

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `question` | string, 0–4000 | 问题文本 |
| `profile` | string, 默认 `analyst` | 形态名，未登记返回 404 |
| `session_id` | string? | 缺省时生成 12 位十六进制新会话 id |
| `answer` | string? | 澄清追问的应答（续会话） |
| `qid` | string? | 关联的问题标识 |
| `tier` | `weak` / `strong` / `auto` | 模型档位，`auto` 由路由判定 |
| `context` | `100k` / `300k` / `600k` | 预算档位；未知值回退到 profile 自带预算，不接受调用方任意数值 |
| `plan` | `auto` / `plan` / `single` | 通路选择，`auto` 由语义路由判定 |

应答为 SSE 流，帧均为一行 `data: <json>`。帧类型：

- **`begin`**：流开始。携带 `session_id`、`profile`、`route`（`task_class` / `tier` / `rule`，路由判定依据）、`idempotent`（本次是否登记幂等键）。
- **`event`**：过程事件，`kind` 标识事件类别，主要类别：
  - 执行过程：`retrieval`（上下文检索）、`tool_call`、`sql`、`message_added`；
  - 关卡：`dry_plan_failed`、`semantic_sql_rejected`、`policy_denied`、`grounding_checked`、`grounding_failed`；
  - 治理：`approval_requested`、`approval_granted`、`approval_denied`；
  - 规划与修复：`replanned`、`repair_attempt`、`repair_escalated`、`compacted`；
  - 澄清：`clarification_requested`（需要用户补充信息，终止本轮）。
- **`result`**：流结束。终答与状态；包含结果表时随帧携带 `result_tables`。`status` 表示结束方式（正常完成 / 触达预算 / 挂起审批等）。

`result` 帧之后流结束。会话写入事件日志，`GET /sessions/{id}/events` 回放时产出同一帧序列。

## `POST /sessions/{id}/approve`

以**审批人凭据**闭合会话内挂起的治理票据：

```json
{"decision": "approve"}
```

`decision` 取 `approve` 或 `deny`。服务端从凭据验证审批人身份，与票据声明的审批人名单比对；成功后票据状态（`approval_granted` / `approval_denied`）进入事件日志，原 `/ask` 的 `pending` 判定据此放行或拒绝。响应与 `/ask` 同帧格式。

审批人身份错误、票据过期（TTL 超时后即为 `deny`）或无挂起票据时的行为见 [架构文档的治理一节](02-architecture.md#治理关卡)。

## `GET /sessions/{id}/events`

从持久事件日志回放会话：进行中的会话从当前偏移增量推送，已结束的会话整体重放。输出与实时流同一帧格式（`begin` → `event`* → `result`），回放转录由同一 reducer 重建（前端 `src/chat/reducer.ts`）。

回放不包含结果表——结果表只在实时 `result` 帧携带，回放转录显示说明文字。这是设计边界，不是缺陷（见 web-console README「设计边界」一节）。

## `GET /api/meta`

返回装配的真实信息（控制台的下拉选项都来自这里，不会出现契约里没有的指标）：

```json
{
  "profiles": ["analyst", "bird_semantic"],
  "metrics": ["订单数"],
  "models": ["orders", "customers"],
  "subjects": ["admin"],
  "tiers": {"weak": "...", "strong": "..."},
  "contexts": {"100k": {"max_turns": 8, "max_tokens": 4000, "...": "..."}},
  "default_context": "100k",
  "plans": ["auto", "plan", "single"],
  "plan_enabled": true
}
```

## 三个机制视图

只读，不改变会话状态，用于契约评审与调试：

- **`POST /api/compile`**：请求体为结构化意图，返回 `plan_text`（LogicalPlan 渲染）、`canonical` SQL、各方言转写（`dialects`）与 `plan`（计划对象）。
- **`POST /api/dryplan`**：请求体 `{"sql": "..."}`，返回 `report`（`DryReport.to_dict()`：checks 与 violations）与 `render`（人读文本）。
- **`POST /api/contract`**：请求体 `{"sql": "..."}`，返回契约核对报告与双引擎（DuckDB / SQLite）行集比对结果；第二引擎拒绝执行时 `verdict` 为空并附错误。

三个视图的渲染文本与 CLI 直接调用输出逐字一致，由 `tests/test_console_contract.py` 锁定。

## 探针

- `GET /healthz`：进程存活，恒返回 `{"status": "ok"}`；
- `GET /readyz`：就绪检查，含一次状态后端写读（`store("readyz:probe", ttl_s=5.0)`）；后端不可用时返回非 2xx。

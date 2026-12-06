# 配置与生产部署

本文覆盖服务端配置、模型网关、鉴权、状态后端、多实例部署与生产检查清单。快速启动见 [README](../README.md#快速开始)。

## 模型网关配置

模型凭据放在本地文件（已被 gitignore），仓库内只有占位示例 `model.local.example.json`：

```json
{
  "base_url": "https://your-gateway.example.com/anthropic",
  "model": "your-model-name",
  "auth_token": "replace-me",
  "max_tokens": 8192
}
```

可选字段 `weak_model`：指定弱档位模型（用于「有哪些列」「取值」等只读结构问题，见[路由](07-agent-design.md#路由规则表不是学习器)）。未配置时弱档位回退到 `model` 同款模型，路由仅产生审计信息，不产生成本差异。

加载逻辑（`agentdatum/model.py` 的 `load_local_config`）：默认读 `model.local.json`；设置 `AGENTDATUM_MODEL_PROFILE` 后读 `model.<profile>.local.json`（如 bench 的 `model.bird.local.json`），文件缺失直接报错。`model.*.local.json` 均被 gitignore，任何真实凭据不得进入版本库。

## 环境变量

全部部署决策通过环境变量传递（`server.py` 的 `config_from_env`）：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AGENTDATUM_DEV_KEYS` | `dev-key=developer:admin;review-key=reviewer_li:admin` | 开发凭据，格式 `key=actor:subject`，分号分隔 |
| `AGENTDATUM_OIDC_ISSUER` / `AGENTDATUM_OIDC_AUDIENCE` | 空 | 同时设置时自动切换到 OIDC 鉴权 |
| `AGENTDATUM_GOVERNANCE` | 默认策略文件 | `none` 完全关闭治理面（仅限本地试用）；否则为策略文件路径 |
| `AGENTDATUM_GROUNDING` | `on` | `none` / `off` / `0` / `false` 关闭答案数字溯源检查（结果表仍返回） |
| `AGENTDATUM_PLAN` | `on` | `none` 关闭多步骤规划 |
| `AGENTDATUM_MCP` | `none` | `none` / `inprocess` / `discovery`，见下文 MCP 一节 |
| `AGENTDATUM_MANIFEST` / `AGENTDATUM_PROFILES` | `contracts/` 下默认文件 | 语义契约与 profile 路径 |
| `AGENTDATUM_CORS_ORIGINS` | `localhost:5173`、`127.0.0.1:5173` | 逗号分隔的额外放行源 |
| `AGENTDATUM_SESSIONS_ROOT` | `var/server/sessions/` | 会话事件日志目录 |
| `AGENTDATUM_STATE_ROOT` | `var/server/state/` | file 状态后端目录 |
| `AGENTDATUM_STATE` | 空 | `file:<path>` 或 `redis:<url>`，显式指定状态后端 |

限流参数在 `ServerConfig` 中默认 `rate_burst=20`、`rate_refill_per_s=1.0`；限流桶按实例独立，多实例部署需按实例容量规划。

## CLI

```text
agentdatum ask <question> [--profile analyst] [--session <id>]
agentdatum serve [--host 127.0.0.1] [--port 8600] [--workers 1]
              [--oidc-issuer URL] [--oidc-audience AUD]
              [--mcp none|inprocess|discovery]
              [--governance none|<policy.yaml>]
              [--grounding on|none] [--plan on|none]
agentdatum bench [--data var/bird] [--select <file|dev>] [--out var/bench/bird]
              [--limit N] [--repeats N] [--arm raw|semantic|both]
              [--budget 100k|300k|600k] [--timeout S] [--judge|--no-judge]
              [--make-smoke N] [--fresh] [--profile bird]
```

`serve` 与 `ask` 使用同一个 `config_from_env`，保证命令行与服务看到同一份契约、profile 与状态后端。

## 鉴权

**开发模式**（默认）：凭据走 `X-API-Key` 请求头。内置 `dev-key`（提问者，actor `developer`）与 `review-key`（审批人，actor `reviewer_li`）仅用于本地试用。生产部署必须设置 `AGENTDATUM_DEV_KEYS` 覆盖，例如：

```bash
export AGENTDATUM_DEV_KEYS="k1=alice:analyst;k2=bob:admin"
```

审批人身份来自凭据绑定的 actor（由 `ApprovalGate` 校验），不是请求体字段——用提问者的 key 调 `/approve` 无法闭合票据。

**生产模式**：同时设置 `AGENTDATUM_OIDC_ISSUER` 与 `AGENTDATUM_OIDC_AUDIENCE` 后切换为 OIDC，凭据走 `Authorization: Bearer <OIDC access token>`。不用 cookie，服务端没有 CSRF 攻击面。

## MCP 模式

| 模式 | 行为 |
| --- | --- |
| `none` | 不装配 MCP（CLI 单机试用默认） |
| `inprocess` | 进程内装配 MCP 工具 |
| `discovery` | 经 stdio 启动子进程 MCP 服务（`mcp_servers/launcher.py` 以 `python -u -m mcp_servers.<module> --transport stdio` 启动） |

仓库自带两个可选 stdio MCP 服务：`southwind_mcp.py`（Southwind 示例数据，只读 `get_schema` / `run_sql`，`run_sql` 限制 SELECT/WITH 且带行数上限）与 `open_data_mcp.py`（开放数据）。

## 状态后端与多实例

`AGENTDATUM_STATE` 选择后端（`state.py` 的 `build_backend`）：

- `file:<path>`（默认）：单机部署，幂等记录与会话索引存储于文件系统；
- `redis:<url>`：多实例共享幂等与状态，需先安装 `uv sync --extra redis`。

多实例部署要点：所有 worker 通过环境变量看到同一份契约与 profile（uvicorn 以 import-string 重建 app）；会话事件日志目录需要持久化卷；限流桶按实例独立。

## 前端部署

```bash
cd web-console && npm ci && npm run build   # 产物在 web-console/dist/
```

`dist/` 由部署方（nginx 或任意静态托管）分发。前端与 API 不同源时设置 `VITE_API_BASE`（构建时注入，如 `https://api.example.com`），并把该源加入 `AGENTDATUM_CORS_ORIGINS`。CORS 允许 `GET/POST/OPTIONS`，放行 `Authorization`、`Content-Type`、`X-API-Key`、`Idempotency-Key` 请求头并暴露 `Idempotency-Replayed`。

## 健康检查与元信息

- `GET /healthz`：存活探针；
- `GET /readyz`：就绪探针（依赖装配完成）；
- `GET /api/meta`：指标、模型、profile、主体与鉴权模式，可用于部署校验。

## 生产检查清单

1. **替换内置密钥**：设置 `AGENTDATUM_DEV_KEYS`，或配置 OIDC；确认内置 `dev-key` / `review-key` 不再生效。
2. **不使用 `AGENTDATUM_GOVERNANCE=none`**：该开关关闭审批、脱敏与请求拒绝规则，仅限本地试用。
3. **治理策略走评审**：审批 / 脱敏 / 拒绝规则是业务决策，改动应经由 diff 评审。
4. **会话目录持久化**：`AGENTDATUM_SESSIONS_ROOT` 指向持久卷，事件日志是审计依据。
5. **多实例用 Redis 状态后端**：幂等重放跨实例一致。
6. **CORS 收窄到实际前端源**：默认只放行本地开发源。
7. **凭据不入库**：`model.*.local.json` 已 gitignore，CI 含 gitleaks 密钥扫描（见 [.github/workflows/ci.yml](../.github/workflows/ci.yml)）。
8. **效果结论先复现**：对外描述效果前用 `agentdatum bench` 在目标模型上复跑并记录参数；录制 trace 不构成准确率证据。

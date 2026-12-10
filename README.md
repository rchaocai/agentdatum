# agentdatum

一个可部署的数据 Agent 服务。后端承担核心机制：语义契约（semantic contract）编译与双执行通路、输出结果与数据源的真值核对、治理关卡（governance gate）与会话事件日志；浏览器控制台是独立前端工程，仅通过 HTTP / SSE 与服务通信，服务端不托管任何页面。

内置的脚本化适配器与录制回放（trace）只用于试用界面和验证协议，不代表模型能力或准确率结论。

## 控制台效果

在线演示：[https://agentdatum.netlify.app](https://agentdatum.netlify.app)（免费托管、稳定性有限；访问异常以 GitHub 仓库为准）

新版控制台采用暗色控制室界面：中文提问后面板展示执行轨迹、生成的 SQL、结果表与图表；复杂问题会拆解为可跟踪的多步计划；机制视图只读呈现语义编译、契约真值、Dry-Plan 与技能库。

**对话、SQL、结果表与图表**

![新版控制台：中文提问后的 SQL、结果表与图表](docs/assets/console-chat.png)

**多步执行计划与逐步结论**

![新版控制台：多步执行计划与逐步结论](docs/assets/console-plan.png)

**机制视图：契约与真值**

![机制视图：契约与真值](docs/assets/console-contract.png)

**机制视图：技能库**

![机制视图：技能库](docs/assets/console-skills.png)

## 目录

```
agentdatum/          后端包：agent、server、CLI、语义编译器、连接器、治理与状态
mcp_servers/      可选 stdio MCP 服务（southwind / open data）
fixtures/         Southwind 示例数据、语义契约、golden 基准、回归 fixture 与录制 trace（traces/）
tests/            服务端与控制台契约测试
web-console/      Vue 3 + Vite 前端，独立安装与部署
docs/             项目文档
```

## 文档

1. [概览与设计动机](docs/01-overview.md)——四类失败模式与对应机制，适用场景判断
2. [架构与核心机制](docs/02-architecture.md)——装配路径、双执行通路、dry-plan 检查、grounding、治理、事件日志
3. [语义契约编写指南](docs/03-semantic-contracts.md)——契约与治理策略的结构、编写规范、验证方法
4. [配置与生产部署](docs/04-operations.md)——环境变量、鉴权、状态后端、多实例、生产检查清单
5. [API 参考](docs/05-api.md)——路由、SSE 帧协议、幂等与探针
6. [BIRD dev 评测结果](docs/06-benchmark-results.md)——已完成的 bench 运行数字与逐题数据（`bench-results/bird/`）
7. [Agent 设计](docs/07-agent-design.md)——循环结构、模型适配、路由、预算、规划与子 agent
8. [Profile 体系](docs/08-profiles.md)——形态声明的六个配置面、内置形态、新形态声明步骤

## 快速开始

```bash
# 后端：安装依赖并运行测试
uv sync
uv run pytest
uv run ruff check .

# 配置模型网关（本地文件，已被 gitignore）
cp model.local.example.json model.local.json   # 填 base_url / model / auth_token（可选 weak_model 指定弱档位模型）

# 终端一：启动服务（内置 dev-key / review-key 仅用于本地试用）
uv run agentdatum serve --mcp inprocess --port 8600

# 终端二：启动控制台
cd web-console
npm ci
npm run dev                                  # http://localhost:5173
```

打开 `http://localhost:5173/#k=dev-key` 即可提问。审批卡上的「批准」需要切换为 `review-key`：审批人由凭据绑定的身份决定，而不是请求体字段。会话数据写入 `var/server/sessions/`（已被 gitignore）。

终端里也可以直接提问：

```bash
uv run agentdatum ask "按城市给出订单数与序号。"
```

`model.local.json` 及 `model.*.local.json` 已被 gitignore，不要提交。

## API

| 路径 | 用途 |
| --- | --- |
| `POST /ask` | 提问，`text/event-stream`：`begin` → `event`* → `result` |
| `POST /sessions/{id}/approve` | 以审批人凭据完成治理审批，帧格式相同 |
| `GET /sessions/{id}/events` | 从持久事件日志回放进行中或已结束的会话 |
| `GET /api/meta` | 指标、模型、profile、主体与鉴权模式 |
| `POST /api/compile` / `/api/dryplan` / `/api/contract` | 三个只读机制视图 |
| `GET /api/replay` | trace 回放视图 |
| `GET /healthz` / `GET /readyz` | 存活与就绪探针 |

凭据通过 `X-API-Key`（开发）或 `Authorization: Bearer <OIDC access token>`（生产）传递，不使用 cookie。相同的 `Idempotency-Key` 重试会返回已记录的结果，不会二次执行。默认 CORS 只放行 `localhost:5173` / `127.0.0.1:5173`；更换前端来源部署时，把控制台源加入 `ServerConfig.cors_origins`。

**生产部署前必须替换内置 `dev-key` / `review-key`**：设置 `AGENTDATUM_DEV_KEYS`，或同时设置 `AGENTDATUM_OIDC_ISSUER` 和 `AGENTDATUM_OIDC_AUDIENCE` 启用 OIDC。`AGENTDATUM_GOVERNANCE=none` 仅用于本地试用，会关闭审批、脱敏与请求拒绝规则，不应在生产环境使用。

常用环境变量：`AGENTDATUM_MCP`（`none` / `inprocess` / `discovery`）、`AGENTDATUM_GOVERNANCE`、`AGENTDATUM_MODEL_PROFILE`、`AGENTDATUM_DEV_KEYS`、`AGENTDATUM_OIDC_ISSUER` / `AGENTDATUM_OIDC_AUDIENCE`。多实例部署可用 `state:redis:<url>` 后端，需额外安装 `uv sync --extra redis`。

## 验证

```bash
uv run pytest                       # 服务端身份、幂等、并发、SSE 与控制台契约
uv run ruff check . && uv run ruff format --check .
cd web-console && npm test          # SSE 解析、帧归约、历史与打字机
cd web-console && npm run build     # vue-tsc + vite，产物在 web-console/dist
```

示例数据由 `fixtures/gen.py` 生成（seed=42），随仓库分发；需要重建时运行 `uv run python fixtures/gen.py`。

## 公开基准（BIRD dev）

`agentdatum bench` 在 BIRD dev 上测量执行准确率（EX），以 A/B 两组对照运行：

- **raw 组（对照组）**：只有 `get_schema` + `run_sql` 两个工具的脚手架，给出与 BIRD 榜单可比的下限数字。
- **semantic 组（实验组）**：用 BIRD 自带的列描述与外键自动生成语义契约，并装配语义检索与 dry-plan 检查。两组使用相同的题目与模型，差值即语义契约机制在公开基准上的边际增益——BIRD 不发布语义层，这是最接近的度量位置；差值为负时也如实呈现。

判定完全采用 BIRD 官方规则：agent 的最终 SQL 在题目自带的 SQLite 上重新执行，与标准答案（golden）的结果做 `set()` 比对（行序无关、重复行合并、无容差）。这与本仓库 fixtures 中 golden 的多集合判定是两种口径，两个数字不能直接对比。对判定错误的题目追加 LLM judge 复核（标准答案不进入复核提示词），区分「BIRD 标注有误」与「真实错误（true error）」；复核结果仅写入文件，不影响判定。

```bash
# 1) 下载 BIRD dev 数据集（约 330MB；var/ 已 gitignore，不要提交）
mkdir -p var/bird
curl -L -o /tmp/dev.zip https://bird-bench.oss-cn-beijing.aliyuncs.com/dev.zip
unzip -q /tmp/dev.zip -d /tmp/bird-dev          # 解出 dev_20240627/（内含 dev_databases.zip）
unzip -q /tmp/bird-dev/dev_20240627/dev_databases.zip -d /tmp/bird-dev/dev_20240627
mv /tmp/bird-dev/dev_20240627/* var/bird/       # dev.json、dev_tables.json、dev_databases/

# 2) 模型配置：bench 默认读取 model.bird.local.json（--profile "" 可回退到 model.local.json）
cp model.local.json model.bird.local.json

# 3) 生成固定的冒烟测试题集（smoke，按难度分层抽样，seed=2026，仅记录题号不记录标准答案）
uv run agentdatum bench --make-smoke 100

# 4) 运行评测（支持断点续跑；中断后重跑会跳过已判定的题目）
uv run agentdatum bench --limit 3                   # 先用 3 题验证流程
uv run agentdatum bench                             # 100 题冒烟测试，A/B 两组对照
uv run agentdatum bench --select dev --budget 300k  # 全量 1,534 题
```

评测产物在 `var/bench/bird/`：`trials-<arm>.jsonl` 逐题记录（status / stopped / pred_sql / judge / tokens 等），报告按 BIRD 官方难度分层输出 EX 与成本延迟。首次运行前 DuckDB 的 sqlite 扩展需要联网下载一次。

一次已完成运行的数字与逐题数据见[评测结果](docs/06-benchmark-results.md)（原始记录随仓库分发在 `bench-results/bird/`）。

## 贡献

Issue 与 Pull Request 见 [CONTRIBUTING.md](CONTRIBUTING.md)；安全漏洞走 [SECURITY.md](SECURITY.md) 的私下报告渠道。CI 覆盖后端 lint 与测试、前端测试与构建、gitleaks 密钥扫描。

`fixtures/traces/` 中的录制 trace 仅作回归测试基线，不作准确率证据；对外引用效果结论前，先用 `agentdatum bench` 在真实模型上复现并记录参数。

本项目以 [MIT](LICENSE) 许可发布。

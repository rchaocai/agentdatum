# 贡献指南

Issue 用于报告问题与提议改进，Pull Request 用于提交改动。

## 开发环境

```bash
# 后端（Python >= 3.11，使用 uv 管理依赖）
uv sync
uv run pytest                 # 服务端与控制台契约测试
uv run ruff check .           # lint
uv run ruff format --check .  # 格式检查

# 前端（web-console/，独立工程）
cd web-console
npm ci
npm test                      # SSE 解析、帧归约、历史与打字机
npm run build                 # vue-tsc + vite 类型检查与构建
```

## 提交前自检

- `uv run pytest` 与 `npm test` 通过；
- `ruff check` 与 `ruff format --check` 无告警；
- 本地凭据与运行时状态不进入版本库：`model.local.json` / `model.*.local.json` / `var/` 已被 gitignore；
- 涉及 API 行为变更时，同步更新 README 的 API 表与相关测试。

## 提交约定

- 一个 PR 对应一项改动，保持可审；
- 提交信息首行说明动机，正文展开取舍；
- CI（lint / pytest / 前端测试 / 密钥扫描）通过后合并。

## Bug 报告

Bug 报告需包含：复现步骤、预期与实际行为、脱敏后的后端日志、相关会话 trace（如有）。日志中不得包含 token、API key 或会话敏感数据。

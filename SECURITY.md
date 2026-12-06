# 安全策略

## 漏洞报告

安全漏洞不接受公开 Issue。请通过 GitHub「Report a vulnerability」（仓库 Security 页 → Private vulnerability reporting）私下提交，写明复现条件、影响面与必要的日志证据。维护者确认受理后评估严重级别，协调修复与披露节奏。

## 安全边界

以下默认值面向本地试用，生产部署前必须逐项确认：

- 内置 `dev-key` / `review-key` 仅用于本地试用。生产环境以 `AGENTDATUM_DEV_KEYS` 覆盖，或配置 `AGENTDATUM_OIDC_ISSUER` / `AGENTDATUM_OIDC_AUDIENCE` 启用 OIDC 鉴权。
- `AGENTDATUM_GOVERNANCE=none` 关闭审批、脱敏与请求拒绝规则，仅限本地试用。
- 默认 CORS 仅放行 `localhost:5173` 与 `127.0.0.1:5173`，更换前端来源时更新 `ServerConfig.cors_origins`。
- 模型网关凭据仅存放于 `model.local.json`（已被 gitignore）；仓库内只有 `model.local.example.json` 占位示例。

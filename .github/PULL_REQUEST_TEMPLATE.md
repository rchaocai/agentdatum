<!-- 标题一句话说明改动；一个 PR 对应一项改动 -->

## 改动内容

-

## 动机与取舍

-

## 自检

- [ ] `uv run pytest` 通过
- [ ] `uv run ruff check .` 与 `uv run ruff format --check .` 通过
- [ ] `cd web-console && npm test` 与 `npm run build` 通过（前端改动时）
- [ ] 未引入本地凭据或运行时状态（`model.local.json` / `var/` 已被 gitignore）
- [ ] 涉及 API 行为变更时，README 的 API 表已同步更新

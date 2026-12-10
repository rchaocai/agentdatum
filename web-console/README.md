# agentdatum web-console

agentdatum 服务（`agentdatum/server.py`）的浏览器控制台，提供对话式主界面。这是一个**独立部署的前端工程**：服务端不托管本工程的任何产物，两侧仅通过 HTTP API 契约（含 CORS）通信。

## 结构

```
src/
├── api/
│   ├── types.ts     # 与服务端的帧（frame）契约：begin / event / result / approval / clarification / end / error
│   ├── client.ts    # fetch 封装；凭据通过 X-API-Key 或 Authorization 请求头传递
│   └── sse.ts       # parseSSEBuffer（纯函数，vitest 覆盖）+ streamSSE（POST）/ streamSSEGet（回放）
├── chat/
│   ├── types.ts     # 消息块模型（user / turn / tool / final / approval / clarify / note）
│   └── reducer.ts   # 帧→消息块的纯归约：实时流、审批流与 GET 回放共用同一推导
├── stores/
│   ├── auth.ts      # 凭据（sessionStorage）与 /api/meta
│   ├── chat.ts      # 活动转录：applyFrame → reducer
│   └── history.ts   # 会话历史（localStorage 只存 id 与标题，上限 50）
├── composables/
│   ├── useAsk.ts    # /ask 与 /approve 两扇门：beginStream 代际守卫 + AbortController + 传输错误恢复
│   ├── useReplay.ts # 会话回放（GET /sessions/{id}/events，可选 ?follow=true 尾随在跑会话）
│   └── useTypewriter.ts
├── ui/              # 设计令牌 tokens.css + 微图标 / Popover / CopyButton / StatusDot / 共享标签与 echarts 暗色主题
├── components/      # chat/ 下 11 个对话组件 + mechanism/Workbench + ResultTables / SheetChart / AuthPanel
├── views/           # ChatView（/c/:id 深链）/ MechanismDrawer（/m/:view 五个机制视图）
└── router/
```

## 开发

```bash
# 终端一（后端服务：先在仓库根目录配置 model.local.json）
cd .. && uv run agentdatum serve --mcp inprocess

# 终端二：启动控制台（Vite 将五个 API 路径代理到 127.0.0.1:8600）
npm install
npm run dev          # http://localhost:5173
```

在页面右上角填写 API key 并点击「连通」，或直接打开 `http://localhost:5173/#k=dev-key`（凭据写入后立即从地址栏移除）。审批卡上的「批准」需要换用 `review-key`：审批人是凭据验证出的身份，而不是请求体字段。

## 构建与部署

```bash
npm run build        # 产物在 dist/，由部署方（nginx / 任意静态托管）分发
npm run test         # vitest：SSE 解析、帧归约的实时/回放等价、会话历史、打字机速率
```

部署到与 API 不同源时，设置 `VITE_API_BASE`（如 `https://api.example.com`），并把该源加入服务端 `ServerConfig.cors_origins`。

## 鉴权模型

凭据只存在于浏览器 sessionStorage（关闭标签页即失效），每次请求通过请求头携带：开发模式用 `X-API-Key`，生产模式用 `Authorization: Bearer <OIDC access token>`。不使用 cookie，服务端因此没有 CSRF 攻击面；凭据不会写入服务端。

## 设计边界

- 终答的打字机效果（typewriter）只是渲染手法：事件流才是真实增量，终答在 result 帧一次性完整到达，渐进揭示可以点击跳过（选中文本时点击不跳过；`prefers-reduced-motion` 下不动画）。
- 回放不包含结果表——结果表只在实时 result 帧中携带，回放转录显示说明文字，而不是表现为数据丢失。
- 会话历史只存 id 与标题；转录内容始终从服务端事件日志重放重建，本地不保存副本。
- 五个机制视图（编译 / dry-plan / 契约与真值 / trace 回放 / 技能库）只读，不改变会话状态；其渲染文本与 CLI 直接调用输出逐字一致（由 Python 侧 `tests/test_console_contract.py` 锁定）。
- 单个 turn 内原始事件的折叠上限为 200 条——进度视图不是审计视图，审计依赖 trace 回放与事件日志本身。
- 流的归属：同一时刻至多一个流写入转录 store。每扇门（提问 / 审批 / 回放）经 `beginStream` 取代上一条流并凭代际号丢弃迟到帧；「停止」只断开接收——服务端执行继续写入事件日志，横幅可一键 `follow=true` 重新跟随。断开期间禁止追加提问（防 `session_busy` 与日志交错），审批不受限（挂起的运行本就在等待票据）。
- 视觉：暗色控制室主题（`ui/tokens.css` 设计令牌，九个旧令牌名保留为别名）；字体仅捆绑同源的 IBM Plex Mono（等宽用于 SQL / ID / 数字），中文正文保持系统 CJK 栈，无任何外部请求。
- 前端验收：`npm test` / `npm run build`；后端验收：`uv run pytest`。两侧互不依赖。

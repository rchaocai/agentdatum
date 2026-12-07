# 免费云端部署指南

目标形态：客户打开网页链接即可使用，测试数据为 BIRD 数据集。

```
浏览器 ──> 前端（Netlify / Cloudflare Pages，免费静态托管）
              │  VITE_API_BASE 指向后端
              └──> 后端（Render 免费档 Docker，512MB 内存 / 0.1 CPU）
                        │  BIRD parquet + 语义契约
                        └──> LLM 网关（ANTHROPIC_BASE_URL / ANTHROPIC_AUTH_TOKEN）
```

免费档限制：后端 15 分钟无访问休眠，唤醒约 1 分钟；512MB 内存对演示数据
（financial 全部 parquet 约 11MB）足够；磁盘临时，重启后会话历史丢失。

---

## 1. 数据准备：BIRD → parquet

```bash
# 从官方 https://bird-bench.github.io/ 下载 BIRD dev，解压出 dev_databases/
python scripts/bird_to_parquet.py --sqlite-dir <解压目录>/dev_databases --db financial
git add fixtures/bird/financial/*.parquet contracts/bird/financial.yaml
git commit -m "ship financial (BIRD) as the serving contract"
```

- 默认部署 `financial`（银行/贷款/交易域，最贴近业务演示）。要换库（如
  `formula_1`、`california_schools`），改 `--db` 并同步更新部署环境变量。
- 其他现成契约见 `contracts/bird/`。

## 2. 后端：Render 免费档

1. Render Dashboard → **New → Web Service** → 连接本 GitHub 仓库：
   - Runtime 选 **Docker**（Render 自动识别仓库根的 `Dockerfile`，入口脚本已按
     `PORT` 环境变量绑定端口）。
   - Health Check Path 填 `/healthz`（无需鉴权，见 `agentdatum/server.py`）。
   - Instance Type 选 Free。

2. Web Service → **Environment** 配置：

| 变量 | Secret? | 说明 |
|---|---|---|
| `AGENTDATUM_MODEL` | 否 | 网关模型名（生成 `model.local.json` 用） |
| `ANTHROPIC_BASE_URL` | 否 | LLM 网关地址 |
| `ANTHROPIC_AUTH_TOKEN` | **是** | 网关令牌 |
| `AGENTDATUM_DEV_KEYS` | **是** | 例如 `k7Gq...=developer:admin`，key 给客户在页面输入 |
| `AGENTDATUM_CORS_ORIGINS` | 否 | 前端域名，逗号分隔，如 `https://xxx.netlify.app`（不带尾斜杠） |
| `AGENTDATUM_WEAK_MODEL` | 否 | 可选，弱档模型名 |

契约/数据变量已在镜像里默认（`Dockerfile`）：`AGENTDATUM_MANIFEST=contracts/bird/financial.serve.yaml`
（由 `financial.yaml` 派生、去掉 bench 专用口径的产品服务面契约）、
`AGENTDATUM_PROFILES=contracts/bird/profiles.yaml`、`AGENTDATUM_FIXTURES=fixtures/bird/financial`、
`AGENTDATUM_GOVERNANCE=none`。换库时覆盖这三个即可。

3. `AGENTDATUM_DEV_KEYS` 里给客户的 key 使用强随机串；泄露后在环境变量里轮换。

## 3. 前端：Netlify

1. Netlify → Import from Git → 选本仓库（仓库根的 `netlify.toml` 已配置：
   base=`web-console`，publish=`dist`，SPA 回退）。
2. Site configuration → Environment variables：

| 变量 | 值 |
|---|---|
| `VITE_API_BASE` | `https://<你的服务>.onrender.com` |

3. 部署完成后拿到 `https://<站点>.netlify.app`，把它填进后端 `AGENTDATUM_CORS_ORIGINS`。

Cloudflare Pages 等价配置：build command `npm run build`，output `web-console/dist`，
env 同上；SPA 回退由 `web-console/public/_redirects` 提供。

## 4. 使用流程

1. 打开前端链接 → 连接页输入 `AGENTDATUM_DEV_KEYS` 的 key（存 sessionStorage，不发后端持久化）。
2. 对话页 profile 会自动落到服务端唯一的形态 `bird_semantic`。
3. 用中文直接问 BIRD 数据，例如 financial 库：
   - 「1997 年每个地区的账户数量和平均余额」
   - 「有哪些客户持有金卡？他们所在地区的失业率是多少」

## 5. 自检清单

- [ ] `python scripts/bird_to_parquet.py ...` 输出「完成」且 parquet 已提交
- [ ] Render 日志无「没有 parquet」警告，`curl https://<服务>.onrender.com/healthz` 返回 200
- [ ] 前端能连接并出现形态下拉框
- [ ] 从前端发起一次真实提问得到带数据的回答

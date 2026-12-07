#!/bin/sh
# model.local.json 的 model 字段没有环境变量回落（model.py 只读文件），
# 所以启动时从环境变量生成它；未设置 AGENTDATUM_MODEL 时跳过。
set -e

if [ -n "$AGENTDATUM_MODEL" ]; then
  python - <<'PY'
import json
import os

cfg = {
    "model": os.environ["AGENTDATUM_MODEL"],
    "max_tokens": int(os.environ.get("AGENTDATUM_MAX_TOKENS", "8192")),
}
for env_name, key in (
    ("ANTHROPIC_BASE_URL", "base_url"),
    ("ANTHROPIC_AUTH_TOKEN", "auth_token"),
    ("ANTHROPIC_API_KEY", "api_key"),
    ("AGENTDATUM_WEAK_MODEL", "weak_model"),
):
    value = os.environ.get(env_name, "").strip()
    if value:
        cfg[key] = value

with open("/app/model.local.json", "w", encoding="utf-8") as fh:
    json.dump(cfg, fh, indent=2)
PY
fi

PORT="${PORT:-7860}"

if [ -n "$AGENTDATUM_FIXTURES" ] && ! ls "$AGENTDATUM_FIXTURES"/*.parquet >/dev/null 2>&1; then
  echo "警告：$AGENTDATUM_FIXTURES 下没有 parquet；先在仓库运行 scripts/bird_to_parquet.py 生成并提交" >&2
fi

exec agentdatum serve --host 0.0.0.0 --port "$PORT" --workers 1

# agentdatum 服务容器：从源码树运行 FastAPI 后端，保证
# fixtures/semantic 默认清单路径可解析（wheel 安装会丢失 fixtures）。
# 为 Hugging Face Spaces（免费档）构建，也可在任何 Docker 主机运行。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    AGENTDATUM_MCP=none

WORKDIR /app

# `pip install -e .` 只接第三方依赖，包本身留在 /app 源码树里运行
COPY pyproject.toml ./
COPY agentdatum ./agentdatum
COPY mcp_servers ./mcp_servers
COPY fixtures ./fixtures
COPY contracts ./contracts
RUN pip install --no-cache-dir -e .

COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

# 免费平台的磁盘是临时的；有持久盘的主机用环境变量改到持久目录
ENV AGENTDATUM_SESSIONS_ROOT=/tmp/agentdatum/sessions \
    AGENTDATUM_STATE_ROOT=/tmp/agentdatum/state

# 默认面向客户的 BIRD 数据面：契约 + profiles + parquet 三件一套，
# 换数据集只需覆盖这三个变量（数据用 scripts/bird_to_parquet.py 生成；
# serve 契约由原契约去掉 bench 专用口径派生，见文件头注释）
ENV AGENTDATUM_MANIFEST=/app/contracts/bird/financial.serve.yaml \
    AGENTDATUM_PROFILES=/app/contracts/bird/profiles.yaml \
    AGENTDATUM_GOVERNANCE=none \
    AGENTDATUM_FIXTURES=/app/fixtures/bird/financial \
    AGENTDATUM_GROUNDING=off

EXPOSE 7860
ENTRYPOINT ["docker-entrypoint.sh"]

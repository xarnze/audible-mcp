FROM ghcr.io/astral-sh/uv:0.12.5 AS uv
FROM python:3.13-slim AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/audible-mcp UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
WORKDIR /build
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY src/ src/
RUN uv sync --locked --no-dev --no-editable

FROM python:3.13-slim
RUN groupadd -g 10001 audible && useradd -u 10001 -g audible -M -s /usr/sbin/nologin audible \
    && install -d -m 0700 -o audible -g audible /data /data/auth
COPY --from=build /opt/audible-mcp /opt/audible-mcp
ENV PATH="/opt/audible-mcp/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    AUDIBLE_AUTH_FILE=/data/auth/audible.json DATABASE_PATH=/data/audible.db \
    MCP_HOST=0.0.0.0 MCP_PORT=8080
WORKDIR /opt/audible-mcp
USER 10001:10001
ENTRYPOINT ["audible-mcp"]
CMD ["serve"]

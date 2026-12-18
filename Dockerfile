FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

FROM python:3.15.3-alpine3.24@sha256:8dd93c7c85ffa0a934cdbc771f47a0ed90866abb0a0a06ecc3a158764db1d9f1 AS builder

COPY --from=uv /uv /uvx /bin/
ENV UV_LINK_MODE=copy
ENV UV_PYTHON_DOWNLOADS=0
ENV UV_COMPILE_BYTECODE=1
ENV UV_NO_PROGRESS=1

WORKDIR /app

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --all-extras --no-install-project --no-dev --no-editable

COPY pyproject.toml uv.lock LICENSE README.md ./
COPY src/ ./src/

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --all-extras --no-dev --no-editable


FROM python:3.15.3-alpine3.24@sha256:8dd93c7c85ffa0a934cdbc771f47a0ed90866abb0a0a06ecc3a158764db1d9f1
LABEL org.opencontainers.image.title="Ghostfolio MCP Server" \
      org.opencontainers.image.description="MCP server for Ghostfolio management" \
      org.opencontainers.image.url="https://github.com/mhajder/ghostfolio-mcp" \
      org.opencontainers.image.documentation="https://github.com/mhajder/ghostfolio-mcp#readme" \
      org.opencontainers.image.authors="Mateusz Hajder" \
      org.opencontainers.image.source="https://github.com/mhajder/ghostfolio-mcp" \
      org.opencontainers.image.vendor="Mateusz Hajder" \
      org.opencontainers.image.licenses="AGPL-3.0-or-later" \
      io.modelcontextprotocol.server.name="io.github.mhajder/ghostfolio-mcp"
ENV PYTHONUNBUFFERED=1

RUN apk upgrade --no-cache \
    && python -m pip uninstall --root-user-action=ignore -y pip \
    && rm -rf /usr/local/lib/python3.*/ensurepip \
              /usr/local/lib/python3.*/idlelib \
              /usr/local/lib/python3.*/tkinter \
              /usr/local/lib/python3.*/turtledemo \
              /usr/local/include \
              /usr/local/bin/idle* /usr/local/bin/pydoc* /usr/local/bin/python*-config \
    && apk add --no-cache ca-certificates-bundle \
    && apk del --no-cache apk-tools \
    && addgroup -g 10001 appuser \
    && adduser -D -u 10001 -G appuser appuser \
    && mkdir -p /data \
    && chown appuser:appuser /data

COPY --from=builder /app/.venv /app/.venv

WORKDIR /app

USER 10001:10001

ENV PATH="/app/.venv/bin:$PATH"

# OAuth state for OIDC; mount a volume on /data to persist it
ENV FASTMCP_HOME=/data

HEALTHCHECK \
  --interval=15s \
  --timeout=10s \
  --start-period=5s \
  --retries=3 \
  CMD ["python", "-m", "ghostfolio_mcp.healthcheck"]

ENV MCP_TRANSPORT=http
ENV MCP_HTTP_HOST=0.0.0.0
ENV MCP_HTTP_PORT=8000

EXPOSE 8000

ENTRYPOINT ["ghostfolio-mcp"]

# syntax=docker/dockerfile:1

# python:3.14-slim, pinned by digest (multi-arch index)
ARG PYTHON_IMAGE=python:3.14-slim@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e

FROM ${PYTHON_IMAGE} AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PATH=/opt/venv/bin:$PATH
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin app

# uv, pinned with its hash. Only the stages that install dependencies have it, not the image that runs.
FROM base AS uv
COPY requirements-uv.txt /tmp/requirements-uv.txt
RUN pip install --require-hashes --no-deps --only-binary=:all: -r /tmp/requirements-uv.txt
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1
WORKDIR /build
COPY pyproject.toml uv.lock ./

# Runtime dependencies only: the versions and hashes of uv.lock, from wheels.
FROM uv AS deps
RUN uv sync --frozen --no-dev --no-install-project --no-build

# Test image: the runtime dependencies plus pytest and ruff, with the tests and skills. Not published.
FROM uv AS test
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
RUN uv sync --frozen --no-install-project --no-build
WORKDIR /src
COPY pyproject.toml README.md ./
COPY examples ./examples
COPY skills ./skills
COPY src ./src
COPY tests ./tests
USER app
ENV PYTHONPATH=/src/src:/src
CMD ["python", "-m", "pytest", "-p", "no:cacheprovider"]

FROM base AS runtime
LABEL org.opencontainers.image.title="bottega-mcp" \
      org.opencontainers.image.description="MCP server that generates and edits images, and generates videos, through an OpenAI-compatible gateway, for Open WebUI" \
      org.opencontainers.image.licenses="MIT"
# ffmpeg takes the poster frame of a video for the gallery.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
COPY --from=deps /opt/venv /opt/venv
COPY src/bottega_mcp /app/bottega_mcp
# Result files and their metadata: owner-only, for a volume mounted here so that results survive a
# restart (a new named volume takes this owner and mode).
RUN install -d -o app -g app -m 700 /var/cache/bottega-mcp
ENV PYTHONPATH=/app \
    BOTTEGA_MCP_PORT=8000 \
    BOTTEGA_MCP_STORE_DIR=/var/cache/bottega-mcp
WORKDIR /app
USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --start-interval=2s --retries=3 \
    CMD ["python", "-m", "bottega_mcp.healthcheck"]
CMD ["python", "-m", "bottega_mcp"]

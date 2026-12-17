# IceArchive container: the bot and its maintenance commands.
# Build: docker build -t icearchive:dev .
# Runs as an unprivileged user; secrets arrive as files under /run/secrets (see compose.yaml).

ARG PYTHON_VERSION=3.13

FROM python:${PYTHON_VERSION}-slim AS build
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv
RUN pip install --no-cache-dir "uv>=0.9,<1"
WORKDIR /src
# Dependencies first, for layer caching.
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project --extra bot --extra render
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable --extra bot --extra render

FROM python:${PYTHON_VERSION}-slim
LABEL org.opencontainers.image.title="IceArchive" \
      org.opencontainers.image.description="Archives one Discord server's chat and publishes it yearly into IceTome" \
      org.opencontainers.image.licenses="AGPL-3.0-only"
RUN groupadd --system --gid 10001 icearchive \
 && useradd --system --uid 10001 --gid icearchive --home-dir /var/lib/icearchive icearchive \
 && install -d -o icearchive -g icearchive -m 0700 /var/lib/icearchive /var/lib/icearchive/blobs
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 ICEARCHIVE_CONFIG=/etc/icearchive/icearchive.toml
USER icearchive
WORKDIR /var/lib/icearchive
ENTRYPOINT ["icearchive"]
# Phase 0: check settings, database and migrations. Phase 2 changes this to `bot`.
CMD ["check"]

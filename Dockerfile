# syntax=docker/dockerfile:1
#
# The agent-runner image. It runs as two processes:
#
#   docker run agent-runner api      takes and shows runs
#   docker run agent-runner worker   has the agents work on them

ARG PYTHON_VERSION=3.12

# ---- build: the locked dependencies and the package -------------------------
FROM python:${PYTHON_VERSION}-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 UV_PYTHON_DOWNLOADS=never
WORKDIR /app
# Dependencies first: this layer is reused until the lock file changes.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-install-project --no-build
COPY src/ src/
ENV PYTHONPATH=/app/src
# Leave out the compression library's second copy, which CPython never loads.
# Then prove that everything still loads.
RUN rm .venv/lib/python3.12/site-packages/zstandard/_cffi.*.so \
    && .venv/bin/python -m compileall -q src \
    && .venv/bin/python -c "import zstandard, agent_runner.bootstrap; zstandard.compress(b'ready?')"

# ---- run: non-root, without pip ----------------------------------------------
FROM python:${PYTHON_VERSION}-slim AS run
RUN pip uninstall --yes --root-user-action=ignore pip \
    && useradd --uid 65532 --no-create-home --shell /usr/sbin/nologin nonroot
WORKDIR /app
COPY --from=build /app/.venv .venv
COPY --from=build /app/src src
# PROFILE (default local) picks resources/config/configuration-<profile>.yaml.
COPY resources/config/ resources/config/
ENV PATH=/app/.venv/bin:$PATH PYTHONPATH=/app/src PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["python", "-m", "agent_runner"]
CMD ["api"]

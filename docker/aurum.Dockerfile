# One image for all three AURUM workloads: ingestion, dbt and modelling.
#
# The point is a reproducible environment: `uv sync --locked` resolves nothing, it
# installs uv.lock, so a run inside the container is the same run tomorrow. On AWS it is
# also the *only* artifact — four ECS task definitions run this image and differ only in
# the command they pass.
#
# Build:  docker compose -f docker-compose.modeling.yml build trainer
# Run:    docker compose -f docker-compose.modeling.yml run --rm trainer \
#           model train -c src/modeling/configs/lgbm_xs_excess_5d.yaml
#
# The first argument selects the workload (`ingest` | `dbt` | `model`) — see
# docker/entrypoint.sh. Docs: docs/operations/training-container.md,
# docs/infra/aws-deployment-plan.md.
#
# A second, slimmer target — `--target mcp` — holds the MCP server and the decision path it
# serves (LightGBM, no SHAP or dbt) for the small EC2 host. It is declared first and the three-workload image stays the
# LAST stage, so a plain `docker build` (CI, compose, ECS) is unchanged and BuildKit never
# builds the mcp stage for it.

# --- mcp: the read-only SQL server, HTTP transport on loopback ---------------------------
FROM python:3.12-slim AS mcp

COPY --from=ghcr.io/astral-sh/uv:0.10.10 /uv /uvx /bin/

# The server speaks streamable-http here and has no auth of its own, so it binds loopback
# (src/mcp/server.py refuses anything else); reach it through an SSM port-forward. Athena,
# Glue, and S3 settings (AWS_REGION, AURUM_LAKE_BUCKET, AURUM_MCP_WORKGROUP,
# AURUM_MCP_STAGING_DIR, AURUM_GLUE_CATALOG, AURUM_MCP_SCHEMAS) arrive as environment
# variables — .env is excluded from the image.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH" \
    AURUM_MCP_TRANSPORT=streamable-http \
    AURUM_MCP_LISTEN_HOST=127.0.0.1 \
    AURUM_MCP_LISTEN_PORT=8000

# libgomp1: the modeling group brings LightGBM, whose wheel links against OpenMP and
# python:3.12-slim does not ship it — without it `import lightgbm` dies on libgomp.so.1 and
# every get_decisions / score_symbols call fails with an unmapped OSError.
RUN apt-get update \
    && apt-get install --no-install-recommends -y libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml uv.lock ./

# --no-default-groups drops dev; [project].dependencies still install (pandas, edgartools,
# yfinance — non-ML), because the ingestion runtime lives there rather than in a group.
RUN uv sync --locked --no-build --no-default-groups --group mcp --group modeling --no-install-project

# Only what src.mcp imports: the package itself and src.utils, plus src.inference and the
# src.modeling pieces it reuses for the get_decisions / score_symbols tools. The model is
# not baked in: it is fetched from S3 on first use (AURUM_ARTIFACTS_BUCKET).
COPY src/__init__.py ./src/__init__.py
COPY src/mcp/ ./src/mcp/
COPY src/utils/ ./src/utils/
COPY src/inference/ ./src/inference/
COPY src/modeling/ ./src/modeling/

RUN useradd --create-home --uid 1000 aurum && chown -R aurum:aurum /app
USER aurum

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import os, socket; socket.create_connection(('127.0.0.1', int(os.environ['AURUM_MCP_LISTEN_PORT'])), 3)"

ENTRYPOINT ["python", "-m", "src.mcp.server"]

# --- default: ingestion, dbt and modelling -----------------------------------------------
FROM python:3.12-slim

# uv comes from its own published image rather than a curl | sh, and is pinned.
COPY --from=ghcr.io/astral-sh/uv:0.10.10 /uv /uvx /bin/

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH" \
    DBT_PROFILES_DIR=/app/docker/dbt

WORKDIR /app

# libgomp1: LightGBM's wheel links against OpenMP, which python:3.12-slim does not ship —
#   without it `import lightgbm` dies on libgomp.so.1.
# git: `dbt debug` probes for a git binary and reports a failed check without one, exiting
#   non-zero. That check is cosmetic here (packages are vendored at build time), but a
#   non-zero exit fails a Step Functions runTask.sync state, and `dbt debug` is the cheapest
#   connectivity smoke test we have.
RUN apt-get update \
    && apt-get install --no-install-recommends -y libgomp1 git \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock ./

# Two sync layers, deliberately.
#
# The first is the ~400 MB ML stack under --no-build, mirroring CI: every modeling
# dependency ships a wheel, and this layer only rebuilds when uv.lock moves.
RUN uv sync --locked --no-build --group modeling --no-install-project

# The second adds dbt (dbt-athena), and it CANNOT use --no-build: dbt-core pulls
# dbt-core-experimental-parser, which publishes an sdist with no wheel. That is the whole
# reason the dbt group is isolated from [project].dependencies (see pyproject.toml) — CI's
# install path keeps --no-build; only the image relaxes it, and only for this group.
RUN uv sync --locked --group dbt --group modeling --no-install-project # NOSONAR - see above

# Then the source, which changes on every commit. src/transformation/ is included: the
# image runs dbt, and the model registry reads the dbt manifest for its lineage hash.
COPY src/ ./src/
COPY docker/ ./docker/
COPY main.py ./

# dbt_packages/ is gitignored, so it is not in the build context. Vendor the packages at
# build time or `dbt build` fails at runtime on a missing dbt_utils.
WORKDIR /app/src/transformation/aurum_dwh
RUN dbt deps
WORKDIR /app

# Non-root. On AWS the EFS access point is configured with the same uid/gid so the
# bind-mounted models/ and data/ are writable; locally they are host-owned, so override
# with `user:` in compose if your uid is not 1000
# (docs/operations/training-container.md).
RUN useradd --create-home --uid 1000 aurum \
    && chmod +x /app/docker/entrypoint.sh \
    && chown -R aurum:aurum /app
USER aurum

ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["model", "--help"]

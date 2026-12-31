# AURUM — Training Container

**Status:** Implemented ([#57](https://github.com/Analyst-Ninja/aurum/issues/57), Phase 6);
extended to ingestion and dbt in [#72](https://github.com/Analyst-Ninja/aurum/issues/72) and to inference decisions later
**Related:** [training-and-retraining.md](../modeling/training-and-retraining.md) §9 ·
[pipeline-runbook.md](../modeling/pipeline-runbook.md) · [cicd.md](cicd.md) ·
[aws-deployment-plan.md](../infra/aws-deployment-plan.md)

---

## 1. What this is

One image and one compose service that run the modelling CLI with a pinned dependency
set. Training on the host works, but "works" depends on whatever Python happens to be
installed: `metadata.json` *records* package versions, it does not *enforce* them. The
container closes that gap — `uv sync --locked` resolves nothing, it installs `uv.lock`.

**One image, four workloads.** #57 built this for training only. #72 widened it to
ingestion and dbt, because the AWS deployment runs them from ECS and one image is simpler
to build, tag and promote than several ([aws-deployment-plan.md](../infra/aws-deployment-plan.md) §4).
`infer` (BUY/SELL/HOLD decisions) was added after. No Airflow and no MLflow; model serving
is the separate slim `mcp` image below.

**A second, slim image.** `docker/aurum.Dockerfile` has an `mcp` build target
(`docker build --target mcp -f docker/aurum.Dockerfile .`): the `mcp` and `modeling` groups, only the
`mcp`, `utils`, `inference` and `modeling` packages, entrypoint `python -m src.mcp.server`. It is what the
EC2 MCP host runs, tagged `mcp-<sha>` ([mcp-server-design.md](../mcp/mcp-server-design.md)). The default
(last) stage is the full image described here.

Files:

| File | Purpose |
|------|---------|
| `docker/aurum.Dockerfile` | `python:3.12-slim` + uv + the `modeling` **and** `dbt` (`dbt-athena`) groups, non-root |
| `docker/entrypoint.sh` | dispatches on the first argument: `ingest`, `dbt`, `model`, `infer` |
| `docker/dbt/profiles.yml` | env-var-templated Athena dbt profile, used **only** inside the container |
| `docker-compose.modeling.yml` | the `trainer` service: `.env`, `AWS_REGION`/`AWS_PROFILE`, `~/.aws` mount, artifact bind mounts |
| `.dockerignore` | keeps the build context to source + lockfile |

## 2. Running it

```bash
docker compose -f docker-compose.modeling.yml build trainer     # first time, or after uv.lock moves

docker compose -f docker-compose.modeling.yml run --rm trainer \
  model train -c src/modeling/configs/lgbm_xs_excess_5d.yaml
```

**The first argument after `trainer` picks the workload**; everything after it goes to that
CLI unchanged, so the container takes the same arguments the host CLIs do:

```bash
docker compose -f docker-compose.modeling.yml run --rm trainer model  train    -c <cfg>
docker compose -f docker-compose.modeling.yml run --rm trainer model  backtest -c <cfg> --version latest
docker compose -f docker-compose.modeling.yml run --rm trainer ingest -c src/ingestion/configs/yahoo/ohlcv_1d.yaml -f False
docker compose -f docker-compose.modeling.yml run --rm trainer dbt    build --select aurum_bronze
docker compose -f docker-compose.modeling.yml run --rm trainer dbt    debug
docker compose -f docker-compose.modeling.yml run --rm trainer infer  decide
```

The stock image has the `dbt` and `modeling` groups only. `src/paper` needs the `paper` and `backtesting`
groups, so run it on the host (`uv run --group paper ...`) or add the groups to the build; see
[../paper/paper-trading.md](../paper/paper-trading.md) and [local-setup.md](local-setup.md).

Anything that is not `ingest`, `dbt`, `model` or `infer` is `exec`'d verbatim, so `sh`, `id` and
`--help` still work for debugging.

> **Migrating from the #57 form:** the entrypoint used to be `python -m src.modeling.cli`,
> so `run --rm trainer train -c …` worked directly. It is now
> `run --rm trainer **model** train -c …`.

The full 11-step pipeline, including the dbt steps that run on the host, is in
[pipeline-runbook.md](../modeling/pipeline-runbook.md).

## 3. Five decisions worth knowing

### The warehouse is serverless (Amazon Athena + Iceberg)

The container connects directly to **Amazon Athena (Engine v3), AWS Glue, and S3** — there is no
local database service or `host.docker.internal` Postgres networking. `docker-compose.modeling.yml`
mounts `~/.aws:/home/aurum/.aws:ro` and passes `AWS_REGION` and `AWS_PROFILE` so local runs
authenticate with your AWS CLI credentials (on ECS Fargate, the `aurum-ecs-task` IAM role supplies
credentials automatically).

Nothing in `src/modeling/configs/*.yaml` changes for the container — the configs reference
env var *names* (`region_env: AWS_REGION`, `workgroup_env: AURUM_ATHENA_WORKGROUP`,
`staging_dir_env: AURUM_ATHENA_STAGING_DIR`, `lake_bucket_env: AURUM_LAKE_BUCKET`,
`catalog_env: AURUM_GLUE_CATALOG`).

### Configuration comes from `.env` and `~/.aws`, never the image

`env_file: .env` passes `AWS_REGION`, `AURUM_LAKE_BUCKET`, `AURUM_ATHENA_WORKGROUP`,
`AURUM_ATHENA_STAGING_DIR`, `AURUM_GLUE_CATALOG`, `AURUM_ATHENA_DB_{LANDING,BRONZE,SILVER,GOLD}`,
and `SEC_USER_AGENT` in as environment variables at run time. `.env` is in `.dockerignore`, so it is
not in the build context and cannot end up in a layer.

### The commit has to be passed in

`models/<version>/` is named `{date}-{git short sha}`, and the image contains neither the
`.git` directory nor a git binary. Left alone, every container run would be stamped
`{date}-unknown`, and two runs on the same day would silently overwrite each other.

So `git_sha()` honours `AURUM_GIT_SHA`, and compose forwards it:

```bash
AURUM_GIT_SHA=$(git rev-parse HEAD) \
  docker compose -f docker-compose.modeling.yml run --rm trainer \
    model train -c src/modeling/configs/lgbm_xs_excess_5d.yaml
```

Unset, it falls back to `git rev-parse` (which is how host runs resolve it) and then to
`unknown`. Always set it for a run whose artifacts you intend to keep.

### dbt needs its own sync layer, and it cannot use `--no-build`

The Dockerfile runs `uv sync` **twice**. The first is the ~400 MB ML stack under
`--no-build`, mirroring CI: every modelling dependency ships a wheel, and that layer only
rebuilds when `uv.lock` moves. The second adds the `dbt` group (`dbt-athena`) **without**
`--no-build`, because `dbt-core` pulls `dbt-core-experimental-parser`, which publishes an sdist
and no wheel.

That is the same constraint that keeps `dbt-athena` out of `[project].dependencies` in the
first place (see the comment in `pyproject.toml`). CI's install path is unchanged and still
runs `--no-build`; only the image relaxes it, and only for that one group.

`dbt_packages/` is gitignored, so it is not in the build context either — the image runs
`dbt deps` at build time to vendor dbt_utils, dbt_expectations and dbt_date.

### The container's dbt profile is not the host's

`docker/dbt/profiles.yml` targets Amazon Athena (`type: athena`,
`s3_data_naming: schema_table_unique`, `work_group: aurum-pipeline`, `threads: 4`), templating
`AURUM_ATHENA_STAGING_DIR`, `AURUM_LAKE_BUCKET`, `AWS_REGION`, `AURUM_GLUE_CATALOG`, and
`AURUM_ATHENA_DB_BRONZE`, and `DBT_PROFILES_DIR` points at it.

It deliberately lives under `docker/` rather than inside `src/transformation/aurum_dwh/`.
dbt checks the working directory before `~/.dbt`, so a committed `profiles.yml` in the
project directory would silently hijack **every host run** — `uv run --group dbt dbt debug`
on your machine must keep resolving `~/.dbt/profiles.yml`, and it does.

Because Athena is serverless and executes queries remotely (each container is a thin client),
`threads: 4` controls concurrent query submissions rather than local database memory pressure.

### Artifacts live on the host

Two bind mounts:

- `./models` → `/app/models` — the run registry. Without it, a trained model dies with the
  container.
- `./data` → `/app/data` — the Parquet training cache. Shared with host runs, so a container
  run reuses a cache the host built and vice versa (the cache is keyed on the source table's
  `max(date)`).

## 4. Non-root

The image creates and runs as `aurum` (uid 1000). Verify with:

```bash
docker compose -f docker-compose.modeling.yml run --rm --entrypoint id trainer
# uid=1000(aurum) gid=1000(aurum) groups=1000(aurum)
```

uid 1000 is the first regular user on Linux, which is what makes files written into the
`models/` mount owned by the host user rather than by root. If your host uid differs, add
`user: "${UID}:${GID}"` to the service rather than reverting to root.

## 5. Memory

The container needs more RAM than a default Docker Desktop VM gives it. The panel is
2.9M rows x 228 float32 columns — ~2.6 GB before preprocessing makes its copies — and an
8 GB VM gets the training process OOM-killed shortly after the load, which surfaces as a
bare `exit code 137` with no Python traceback.

**Give the Docker VM at least 12 GB** (Docker Desktop → Settings → Resources → Memory).
Host runs do not hit this because they use the whole machine's memory.

A cheap way to check the plumbing without the full schedule — a two-fold window trains in
a couple of minutes and fits in 8 GB:

```bash
cp src/modeling/configs/lgbm_xs_excess_5d.yaml /tmp/smoke.yaml
cat >> /tmp/smoke.yaml <<'YAML'
splits:
  burn_in_folds: 290
  eval_end_fold: 292
YAML
AURUM_GIT_SHA=$(git rev-parse HEAD) \
  docker compose -f docker-compose.modeling.yml run --rm \
    -v /tmp/smoke.yaml:/app/smoke.yaml trainer model train -c smoke.yaml
```

## 6. Troubleshooting

| Symptom | Cause / fix |
|---------|-------------|
| `Unable to locate credentials` / `NoCredentialsError` | `~/.aws` is not mounted or `AWS_PROFILE` is unset/expired. Verify `docker-compose.modeling.yml` mounts `~/.aws:/home/aurum/.aws:ro` and check `aws sts get-caller-identity` on the host. |
| `AccessDeniedException` on Athena, Glue, or S3 | The active AWS profile or ECS task role lacks permission on `aurum-pipeline`, one of the four `aurum_*` Glue databases, or `aurum-lake-<account_id>`. |
| `BYTES_SCANNED_LIMIT_EXCEEDED` | Query exceeded the Athena workgroup scan cutoff (`aurum-pipeline` is 20 GB). |
| `libgomp.so.1: cannot open shared object file` | The image is missing `libgomp1`, which LightGBM's wheel links against. It is installed in the Dockerfile — this means the layer was skipped, so rebuild without cache. |
| `The lockfile is not up-to-date` during build | `pyproject.toml` changed without `uv lock`. Run `uv lock` on the host and rebuild; CI fails on the same drift. |
| Artifacts missing from `models/` after a run | Started with `docker run` instead of compose, so the bind mounts were absent. |
| `exit code 137`, no traceback | The kernel OOM-killed the process. See §5 — raise the Docker VM to 12 GB. |
| `unrecognized arguments: train` or the modelling `--help` when you wanted a run | The #57 entrypoint went straight to the modelling CLI; it now dispatches on the first argument. Use `trainer model train …`, not `trainer train …`. |
| `Could not find command, ensure it is in the user's PATH: "git"` from `dbt debug` | The image is missing `git`, which `dbt debug` probes for. It is installed in the Dockerfile — the check is cosmetic (packages are vendored at build time), but it makes `dbt debug` exit non-zero, which would fail a Step Functions `runTask.sync` state. Rebuild without cache. |
| `Runtime Error … profiles.yml` inside the container | `DBT_PROFILES_DIR` is unset or `docker/` was not copied into the image. Both are set in the Dockerfile. |

## 7. Verified run

*(Historical baseline)* `20260906-9a3117a` under `models/` was trained entirely in the container
against the legacy Postgres backend: 2,896,633 rows loaded, 15 refits, mean validation IC 0.0325,
~9.5 minutes with a warm Parquet cache and a peak of ~8.5 GB. The Athena + Iceberg pipeline
(`src/modeling/data/loader.py` via `UNLOAD` to Snappy Parquet) caches into the same
`data/training/<table>_<max_date>.parquet` layout, so container training runs identically.

## 8. Not included

No Airflow DAG and no MLflow. Infrastructure and CI/CD live under `infra/terraform/` and
`.github/workflows/terraform.yml` — see [infra-as-code.md](infra-as-code.md) and [cicd.md](cicd.md).

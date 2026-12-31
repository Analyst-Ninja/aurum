# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project state

AURUM runs end to end on **Amazon Athena + S3 + AWS Glue + Apache Iceberg (`dbt-athena`)** and AWS: ingestion, a dbt medallion, modeling, inference, an MCP server and Alpaca **paper** trading are built. The **design** (`docs/architecture/TECHNICAL_SPEC.md`, spec v2.0) still describes a larger target — Kafka backbone, Snowflake medallion, news sentiment, streaming inference — and those parts do not exist.

What actually exists and runs today:

- `src/ingestion/` — a working config-driven ingestion framework (Yahoo OHLCV + EDGAR financial statements → **S3 landing Snappy Parquet registered in AWS Glue (`aurum_landing`)** via `AthenaDataSource`, no Kafka in the code path yet; legacy `PostgresDataSource` remains in `storage/db.py` for backward compatibility).
- `src/transformation/aurum_dwh/` — a dbt project using **`dbt-athena>=1.9.0` (locked `1.11.3`)** pointed at **Amazon Athena Engine v3 / Trino** with **Apache Iceberg** tables in S3 (not Snowflake or Postgres), with the full medallion **`aurum_bronze`**, **`aurum_silver`** and **`aurum_gold`** layers built and verified on AWS: 8 `br_*` mirrors, 3 `stg_*` models, 5 `int_*` feature models, 4 `mart_*` marts (all 20 models are `table_type='iceberg'`, Parquet/Snappy; incremental bronze/silver models use `incremental_strategy='merge'`), 3 seeds, and the full dbt test suite (`PASS=45 WARN=2 ERROR=0` on `int_technicals_daily+`; 2 warn on documented real-data outliers on `price_to_earnings` and `net_margin`). Large time-series models are partitioned by `year(date)` (`br_ohlcv_1min` by `month(datetime)`). Verified live on AWS (Dec 2026): `aurum_gold.mart_stock_screener` 492 rows (5.7s), `aurum_gold.mart_training_set` 2,882,284 rows (95.7s), `aurum_gold.mart_feature_summary` 2,882,284 rows (19.4s). `docs/warehouse/dwh-medallion.md` documents it as built.
- `src/mcp/` — an MCP server over Athena **`aurum_gold` and `aurum_silver`** (`aurum-mcp-readonly` workgroup, 1 GB scan cutoff; IAM denies `aurum_landing` and `aurum_bronze`) with six tools (`list_tables`, `describe_table`, `run_query`, `refresh_catalog`, `get_decisions`, `score_symbols`); catalog from dbt `target/*.json` with a live `information_schema` fallback. Transport is stdio by default or streamable-HTTP (`AURUM_MCP_TRANSPORT`; a non-loopback bind needs `AURUM_MCP_ALLOW_PUBLIC_BIND=1` because HTTP has no auth). Live on a `t3.micro` EC2 (`infra/terraform/mcp_host.tf`, slim `mcp-<sha>` image, SSM port-forward only, read-only IAM role). `docs/mcp/mcp-server-design.md`. Run: `uv run --group mcp python -m src.mcp.server`.
- `src/inference/` — decisions from the newest trained run: `decide` (top decile BUY, bottom SELL, rest HOLD; stale-date guard), `replay` (backtests that rule against a momentum baseline), and the MCP tools `get_decisions` / `score_symbols`. Model `20261231-c77acd9-narrow` was trained from Athena `UNLOAD` Parquet and exported to S3. `docs/inference/inference.md`. Run: `uv run --group modeling python -m src.inference.cli decide`. The signal is weak (holdout IC 0.007, break-even 18 bps); outputs carry that caveat.
- `src/feed/`, `airflow/` — empty `__init__.py` placeholders. `main.py` is empty.
- **`AURUM_NUM_THREADS` overrides LightGBM's thread count.** `ModelParams.num_threads` defaults to 4, tuned for an Apple Silicon laptop whose efficiency cores drag every boosting barrier. Fargate vCPUs are homogeneous, so the ECS train task sets this to its vCPU count; an explicit value in the YAML still beats both.
- **Phase 6 (modeling) is built** (#51–#57). `docs/modeling/` (6 docs) specifies preprocessing, purged walk-forward training, SHAP selection, backtesting and the retraining policy; tracked as epic [#50](https://github.com/Analyst-Ninja/aurum/issues/50) with children #51–#57. Primary target `fwd_ret_5d_excess`, LightGBM regression, flat-file registry under `models/`. `docs/modeling/pipeline-runbook.md` walks the 11-step run.
- `src/paper/` — Alpaca **paper** trading and backtest cross-check (GH-101, PR #102): `rebalance`, `snapshot --watch`, `report`, `backtest`, `crosscheck` via `python -m src.paper.cli`, an `AlpacaBroker` and a `SimBroker`, a SQLite ledger, and vectorbt / backtrader / Lumibot engines (Lumibot runs in a child process with `mcp<2`, because `src/mcp` needs mcp 2.x). Needs the `paper` (and for the engines `backtesting`) groups and `ALPACA_API_KEY` / `ALPACA_SECRET_KEY` in `.env`. Not scheduled on AWS. `docs/paper/paper-trading.md`.
- `tests/` holds the unit tests for `src/ingestion/`, `src/modeling/`, `src/inference/`, `src/mcp/`, `src/paper/` and `src/utils/` (`uv run pytest tests/ --collect-only -q` for the count; do not hard-code it), and the pytest step in CI is live (GH-57). `docker/aurum.Dockerfile` + `docker/entrypoint.sh` + `docker-compose.modeling.yml` run **four** workloads — ingestion, dbt, modelling and `infer` — against a pinned dependency set; the Dockerfile's `mcp` target builds the slim MCP image. No Airflow or MLflow.
- **AWS deployment is built and running on a schedule** — epic [#71](https://github.com/Analyst-Ninja/aurum/issues/71), migrated to serverless Athena/Iceberg in PRs #107–#109: S3 data lake bucket `aurum-lake-<account_id>` (`landing/`, `warehouse/<schema>/<table>/<uuid>/`, `athena-results/{pipeline,mcp}/`, `athena-unload/<uuid>/`), 4 AWS Glue Data Catalog databases (`aurum_landing`, `aurum_bronze`, `aurum_silver`, `aurum_gold`), 2 Athena Engine v3 workgroups (`aurum-pipeline` 20 GB scan cutoff, `aurum-mcp-readonly` 1 GB scan cutoff), one image on ECR run as four ECS Fargate task definitions, three Step Functions state machines on EventBridge Scheduler crons. Legacy RDS (`rds.tf`) is gated behind `var.rds_enabled = false` (not provisioned by default; monthly budget lowered to `$25`). Terraform in `infra/terraform/` (`main.tf`, `athena.tf`, `rds.tf`, `tasks.tf`, `sfn.tf`, `mcp_host.tf`, `variables.tf`, `outputs.tf`, plus `bootstrap/` for the GitHub OIDC role), driven by `scripts/deploy.sh`. `docs/infra/aws-deployment-plan.md` documents the stack and schedule DAG; `docs/warehouse/athena-migration-roadmap.md` records the completed Athena + Iceberg migration.

  | State machine | Cron (UTC) | States |
  |---|---|---|
  | `aurum-daily-market` | `cron(30 22 ? * MON-FRI *)` | `ingest-market` → `dbt` |
  | `aurum-semimonthly-edgar` | `cron(0 6 1,15 * ? *)` | `ingest-market` → `ingest-edgar` → `dbt` |
  | `aurum-monthly-train` | `cron(0 12 1 * ? *)` | `train` |

  **dbt runs after every ingest.** `aurum_gold.mart_features` is only as fresh as the last build, and the EDGAR cron fires on any weekday *or weekend* while the daily machine is MON-FRI only — so the EDGAR machine carries its own `dbt` state rather than waiting for the daily one. It ingests prices before fundamentals because the silver models join the two, and a build over fresh statements and stale prices would be as-of two different dates. On the 1st the three machines run in dependency order: market+EDGAR+dbt 06:00, train 12:00, market+dbt 22:30.

  Each task definition's `command` holds the **whole** logical workflow (`sh -c "a && b && c"`), so the state machines are one or two states rather than the ten the original plan described — see `docs/infra/aws-deployment-plan.md` §2.3 for the trade. `dbt` and `train` deliberately stay separate states: a dbt failure must never reach training. Every ECS state is `ecs:runTask.sync`, which fails on a non-zero container exit, so `src/ingestion/cli.py`'s `sys.exit(1)` is load-bearing. Failures publish to SNS **and** end the execution red.

`README.md` and `docs/ingestion/datasource-framework.md` describe the code as it is; `docs/architecture/TECHNICAL_SPEC.md` describes the target. `repo_structure.md` is an aspirational tree and does not match `src/`.

## Commands

Package/venv managed with **uv** (Python 3.12).

```bash
uv sync --locked --no-build          # install deps from uv.lock
uv run ruff check src/ main.py       # lint (ruff) — the CI gate
uv run ruff check --fix src/ main.py # lint + autofix
uv run pytest tests/ -v              # tests (CI installs the modeling, mcp, paper and backtesting groups)
uv run pytest tests/path::test_name  # run a single test

# run an ingestion feed (config drives everything)
uv run python -m src.ingestion.cli -c src/ingestion/configs/yahoo/ohlcv_1d.yaml            # full load
uv run python -m src.ingestion.cli -c src/ingestion/configs/yahoo/ohlcv_1d.yaml -f False   # incremental
uv run python -m src.ingestion.cli -c src/ingestion/configs/edgar/income_statements_quarterly.yaml -d 2026-01-01
#   -c/--config  path to feed YAML     -d/--run_date  default today
#   -f/--full_load  True|False, default True — False resumes from the watermarks

# empty a feed's landing table before a full reload (GH-75). Only the EDGAR task uses it,
# once per config, immediately before that config's load.
uv run python -m src.ingestion.truncate -c src/ingestion/configs/edgar/income_statements_quarterly.yaml
#   -d/--run_date  default today — the date the min_refresh_gap_days staleness gate measures against

# dbt (project dir must be the dbt project root)
# dbt lives in the `dbt` dependency group, NOT the default sync — `--group dbt` is required on every call
cd src/transformation/aurum_dwh
uv run --group dbt dbt debug                       # profile aurum_dwh reaches Amazon Athena (use DBT_PROFILES_DIR=$PWD/../../docker/dbt)
uv run --group dbt dbt deps                        # dbt_utils + dbt_expectations
uv run --group dbt dbt seed                        # company_meta, concept_map, selected_features (aurum_bronze)
uv run --group dbt dbt build                       # all Iceberg models + all tests
uv run --group dbt dbt build --select bronze       # one layer at a time (bronze|silver|gold)
uv run --group dbt dbt run --select mart_features+ # a model and everything downstream
uv run --group dbt dbt test --select mart_features # tests for one model

# modelling (Phase 6 — GH-51..56 built; see docs/modeling/training-and-retraining.md §9).
# `compare` is #55's gate: narrowed-vs-full holdout ICIR + decile spread, from two metrics.json.
uv sync --group modeling
uv run python -m src.modeling.cli train           -c src/modeling/configs/lgbm_xs_excess_5d.yaml
uv run python -m src.modeling.cli evaluate        -c ... --version 20260905-a9b91fe
uv run python -m src.modeling.cli select-features -c ... --version 20260905-a9b91fe
uv run python -m src.modeling.cli backtest        -c ... --version latest   # writes backtest/report.html
uv run python -m src.modeling.cli compare         -c ..._narrow.yaml --version <narrow> --baseline <full>
uv run python -m src.modeling.cli predict         -c ... --version latest --asof 2026-09-05

# all four workloads inside the one pinned image (GH-57, widened in GH-72). The first arg
# after `trainer` picks the workload — ingest | dbt | model | infer — and the rest goes to that CLI.
# Reaches AWS Athena via mounted ~/.aws and .env Athena vars; ./models and ./data are bind-mounted.
docker compose -f docker-compose.modeling.yml build trainer
docker compose -f docker-compose.modeling.yml run --rm trainer model train -c src/modeling/configs/lgbm_xs_excess_5d.yaml
docker compose -f docker-compose.modeling.yml run --rm trainer ingest -c src/ingestion/configs/yahoo/ohlcv_1d.yaml -f False
docker compose -f docker-compose.modeling.yml run --rm trainer dbt build --select bronze
docker compose -f docker-compose.modeling.yml run --rm trainer infer decide

# decisions and paper trading (the `paper` and `backtesting` groups are not in the stock image — run on the host)
uv run --group modeling python -m src.inference.cli decide              # BUY/SELL/HOLD from latest-narrow
uv run --group modeling python -m src.inference.cli replay              # backtest the decision rule
uv run --group modeling --group paper python -m src.paper.cli rebalance --dry-run   # orders shown, none sent
uv run --group modeling --group paper --group backtesting python -m src.paper.cli crosscheck --start 2024-01-01 --end 2026-10-01 --bar-interval 1Day
```

Add dependencies with `uv add <pkg>` — CI runs `--locked` and fails on `pyproject.toml`/`uv.lock` drift.

**Dependency groups.** `dbt-athena>=1.9.0` (locked `1.11.3`, replacing `dbt-postgres`) sits in a `dbt` group rather than `[project].dependencies`, because dbt is a CLI that `src/` never imports. This keeps it out of the default sync: `dbt-core` pulls `dbt-core-experimental-parser`, which publishes an sdist with no wheel and so cannot install under CI's `--no-build`. `boto3` and `pyarrow` are promoted to `[project].dependencies` for `AthenaDataSource` and `src/utils/athena.py`; `asyncpg`/`greenlet` are removed. **Anything importable by the default runtime path (`src/ingestion`, `main.py`) belongs in `[project].dependencies`; optional subsystems and tooling get their own group.** The rule used to read "anything importable by `src/`"; it was amended for the planned `modeling` group (`lightgbm`, `shap`, `scikit-learn`, …), which `src/modeling/` genuinely imports — pulling a ~400 MB ML stack into the ingestion runtime to satisfy the wording is the worse trade. Unlike `dbt-core`, every modeling dependency ships manylinux wheels, so `--no-build` still holds. See `docs/modeling/training-and-retraining.md` §9.2.

The container image is the one place that relaxes this: `docker/aurum.Dockerfile` runs `uv sync` twice — once with `--no-build --group modeling` (cached, mirrors CI), then again with `--group dbt --group modeling` **without** `--no-build`, because the image has to run dbt. CI's install path is untouched.

## Ingestion framework (`src/ingestion/`)

This is the only substantial subsystem. One YAML config fully specifies a run; nothing is wired in Python.

```
configs/*.yaml ──▶ runner.run_feed() ──▶ factory.create_feed()  ──▶ Feed.run(run_date, full_load)
                                          │                            │
                                          └ create_datasource() ×2      ├ output_ds.get_watermarks()   (incremental only)
                                            (input + output)            ├ input_ds.read_data(run_date, watermarks)
                                                                        ├ Feed.process(df)      ← the only per-feed code
                                                                        ├ _add_write_metadata() ← RUN_DATE, EXECUTION_ID, MD5_HASH
                                                                        └ output_ds.write_data(run_date, df)
```

- **Registry, not imports** — `@register_datasource("yahoo_ohlcv")` / `@register_feed("ohlcv_1d")` (`factory/registory.py`) populate dicts the factory looks up by the config's `type`. Decorators only fire when the module is imported, so **every new feed/datasource module must be imported in `src/ingestion/runner.py`** or the factory raises "type not supported". That file's `F401` unused-import warnings are deliberately ignored in `pyproject.toml`.
- **`BaseDatasource`** (`datasources/base_datasource.py`) — `read_data(run_date, watermarks) -> DataFrame` + `write_data(run_date, df)`. API sources stub out `write_data`; sinks stub out `read_data`. `datasources/api/` = read side, `datasources/storage/` = write side.
- **`BaseFeed`** (`feed/base_feed.py`) — owns the whole run loop, metrics, and error swallowing (`run()` catches everything and returns a metrics dict; it does **not** raise). Subclasses implement only `process()`.
- **Incremental by watermark** — when `full_load` resolves to `False`, the feed calls `output_ds.get_watermarks(group_by, date_column)`, which `SELECT MAX(date) GROUP BY symbol` on the landing table; the datasource then starts each symbol the day after its watermark. A missing table returns `{}` (first run) rather than erroring. Don't add full-refresh paths. `-f/--full_load` is an explicit `True|False` and **defaults to `True`**, so incremental runs need `-f False`; the YAML's `full_load` key is not read.
- **Column convention: uppercase in feeds, `snake_case` at the Athena sink boundary.** Feeds uppercase every column in `process()`; configs, `cols_for_pk`, and watermark columns are all uppercase (`SYMBOL`, `DATE`, `QTR`). `AthenaDataSource` (`datasources/storage/athena.py`, `@register_datasource("athena")`) normalizes column names to `snake_case` on write (`"ADJ CLOSE"` → `adj_close`) and on watermark/freshness queries while leaving `md5_hash` hashing unchanged. Legacy `PostgresDataSource` (`datasources/storage/db.py`) quotes uppercase identifiers directly.
- **Deterministic PK** — `_add_write_metadata` md5s the `cols_for_pk` values into the `primary_key` column. Both keys are required in the output config or the run fails.
- **The read streams into the write.** `BaseFeed.run` iterates `input_ds.read_data_chunks(...)` and processes/writes each chunk before fetching the next, so peak memory is one batch rather than the whole pull. `BaseDatasource.read_data_chunks` defaults to yielding the single frame `read_data` returns, so a source that does not page (EDGAR) is unchanged; `OHLCVDataSource` overrides it and yields per `batch_size` symbol batch. **`process()` therefore runs once per chunk and must stay row-wise** — no cross-symbol or cross-date aggregation in a feed.
- **`batch_size` is the memory knob.** For Yahoo it sets both the request size and the size of the frame held in memory: 100 symbols × 26 years is ~650k rows. Lower it for a backfill on a small task.
- **The default sink is `AthenaDataSource`.** It is pure `boto3` + `pyarrow` (no `pyathena` or `awswrangler`), writes Snappy Parquet objects to `s3://<bucket>/landing/<table>/<run_date>_<uuid>.parquet`, auto-registers a Glue `EXTERNAL_TABLE` in `aurum_landing` with additive schema evolution (`glue.update_table`), and batches S3 prefix deletes in `truncate()` (leaving Glue metadata intact). Watermarks and freshness checks run via Athena queries against the `aurum-pipeline` workgroup. The legacy `PostgresDataSource` (`Database.write_data`, `to_sql(..., chunksize=WRITE_CHUNK_ROWS)` with 50k rows) remains in `storage/db.py` for backward compatibility.
- **The staleness gate skips a run whose landing table is still fresh.** A config carrying
  `min_refresh_gap_days` (the six EDGAR configs set `10`) is checked by
  `src/ingestion/freshness.py` before any fetch: it reads `MAX(run_date)` (via `get_max_value("RUN_DATE")`) from the landing
  table and, if the gap to `run_date` is under the threshold, the feed returns
  `execution_status="SKIPPED_FRESH"` with `row_count=0` and **exits 0** — the CLI only exits
  non-zero on `FAILED`. A missing, empty, or unparseable table is always stale, so a first
  load is never gated. `src/ingestion/truncate.py` runs the same check, and must: truncating
  resets the value the gate measures, so an ungated truncate would make every later run look
  stale. It takes `-d/--run_date` and returns `None` when it skips. The market feeds omit the
  key and are never gated.
- **An empty lake means a full load, whatever `-f` says.** `get_watermarks` returns `{}` when the Glue landing table does not exist, so `-f False` against an empty `aurum_landing` pulls the entire history. Size the task accordingly — `tasks.tf` sizes `aurum-ingest-market` for daily increments, and a backfill needs `run-task --overrides` with more memory.
- **The sink appends and does not deduplicate.** `AthenaDataSource.write_data` uploads a new Parquet file on every write (and legacy `Database.write_data` uses `to_sql(if_exists="append")`). For watermarked feeds that is fine — they only fetch new rows. The EDGAR feeds are `full_load: true` with no watermark columns, so every run re-pulls the whole history and would duplicate ~1.9M rows; `src/ingestion/truncate.py` empties each landing prefix (or table for Postgres) first, which makes it match the `full_load` contract the config already declares. Run it **per config**, not once for all six: a failure halfway through then leaves one table empty rather than all six.
- Config secrets and Athena locations are **env var *names***, not values: Athena configs reference `AWS_REGION`, `AURUM_LAKE_BUCKET`, `AURUM_ATHENA_WORKGROUP`, `AURUM_ATHENA_STAGING_DIR`, `AURUM_GLUE_CATALOG`, and `AURUM_ATHENA_DB_LANDING`. Legacy Postgres configs reference `HOST`, `PORT`, `AURUM_USERNAME`, `AURUM_PASSWORD`; API sources read `SEC_USER_AGENT` from `.env`.

Adding a source: new class in `datasources/api/<vendor>/` with `@register_datasource`, new feed in `feed/` with `@register_feed`, new YAML in `configs/<vendor>/`, then import both in `runner.py`.

## Target architecture (spec §5 — not yet built)

```
datasources/apis → producers → Kafka topics → consumers → Postgres (landing)
                                                              │ Airflow incremental load
                                                              ▼
                                             Snowflake RAW → SILVER → GOLD (dbt medallion)
                                                              │
                                       ┌──────────────────────┴──────────────┐
                                       ▼                                     ▼
                            modeling/ (train + SHAP)              mcp/ (FastMCP NL→SQL)
                                       │
                                       ▼
                          inference/ (live stream + model → decisions)
```

Three ingestion domains that never share code paths: **Market** (Yahoo, minute OHLCV → `market.ohlcv.1m`), **EDGAR** (10-K/10-Q/8-K + XBRL → `edgar.filings`, incremental via daily-index + watermark — see `docs/ingestion/edgar-incremental-ingestion.md`), **News** (headlines → `news.sentiment`; not started).

Invariants to preserve:
- Consumers/sinks write **idempotently**; EDGAR dedup keeps the latest `filed_date` per `(cik, metric, period_end)` so amendments supersede.
- **Incremental everywhere** — no full re-pulls, no full-refresh loads.
- Medallion: RAW mirrors landing, SILVER engineers financials/technicals, GOLD is ML-ready marts. ML and MCP read **only** from GOLD.
- Scope: equities only (S&P 500), minute-level, free data sources only (plus a free Alpaca paper account); decisions are emitted, and the only order placement is Alpaca **paper** trading in `src/paper` — never real money.

## Conventions & gotchas

- **SEC EDGAR / Wikipedia** need an honest `User-Agent` (403 otherwise) and EDGAR is capped at 10 req/s. Get it from `src.utils.env.get_sec_user_agent()` (reads `SEC_USER_AGENT`, raises if unset) — don't hardcode one. `src/utils/env.load_env()` is the single `.env` loader; never `load_dotenv` an absolute path.
- The dbt profile `aurum_dwh` (`docker/dbt/profiles.yml` inside containers; mirror in `~/.dbt/profiles.yml` on the host) targets **Amazon Athena Engine v3** (`awsdatacatalog`) with Apache Iceberg tables under `s3://$AURUM_LAKE_BUCKET/warehouse/`. A separate `aurum` profile points at Snowflake. Schemas are set per layer by `generate_schema_name` (`macros/`), which is overridden so `aurum_bronze`/`aurum_silver`/`aurum_gold` are used verbatim rather than prefixed with the profile schema.
- **SonarCloud** gates every push/PR (`sonar-project.properties`, org `analyst-ninja`); `docs/**` and `nbs/**` excluded.
- CI (`.github/workflows/ci.yml`) runs on `main`, `develop`, `epic/*`, and PRs — one job: ruff + pytest (with coverage) + SonarCloud. The install step is `uv sync --locked --no-build --group modeling --group mcp --group paper --group backtesting`, because the tests import the ML stack, the MCP SDK, `alpaca-py`, backtrader and vectorbt (a missing group shows up as `ModuleNotFoundError` in CI only). `terraform.yml` has two jobs: `validate` (fmt/validate/tflint) on pushes and PRs, and `apply` on merge to `main` only (GH-84) — it waits on the `apply` environment's required reviewer gate, assumes `aurum-github-actions` by OIDC (`infra/terraform/bootstrap/github_oidc.tf`, trust policy allows the main-branch and reviewer-gated environment subjects), and serializes on a `terraform-apply` concurrency group because the S3 backend's `use_lockfile` fails a concurrent run. `bootstrap.yml` repairs that OIDC role with the existing main-branch OIDC subject by default, or with temporary `AWS_BOOTSTRAP_*` keys only for a cold account. **`apply` runs `scripts/deploy.sh apply`, which builds and pushes two images** (the app image tagged `<sha>` and the slim MCP image tagged `mcp-<sha>`) and creates the ECR repo first if missing, so a merge that changes `src/` ships to Fargate with no local step: the push trigger covers `infra/terraform/**` plus everything the image contains (`src/**`, `docker/**`, `main.py`, `pyproject.toml`, `uv.lock`), and `image_tag` is the short SHA of the last commit that touched one of those image paths — not HEAD, so an infra-only commit resolves to the tag already deployed and rebuilds nothing. The job pushes that tag only if `aws ecr describe-images` does not already find it (the repo is `IMMUTABLE`, and the check is what makes a re-run idempotent). This replaced reading `image_tag` off the live task definition, which was a fixed point: the resolved value always equalled the deployed one, so `apply` reported `No changes` forever and code could never ship from CI. `make push` still works locally and is the rollback path (`-var="image_tag=<older sha>"`); `make tf-bootstrap|tf-plan|tf-apply|tf-destroy` wrap `scripts/deploy.sh`. `terraform-destroy.yml` is a manual teardown (type `destroy-aurum`). See `docs/operations/cicd.md` §3.
- GitHub Actions are pinned by full commit SHA — keep that when editing workflows.
- `nbs/` notebooks are exploration only; several source files still carry `if __name__ == "__main__":` scratch blocks with absolute `/Users/codebase/...` paths — don't copy that pattern.

## Documentation map

`docs/` is grouped by subject — `architecture/` (the target system), `ingestion/` + `warehouse/` (as built), `warehouse/rationale/` (why each model is shaped that way), `modeling/` (Phase 6 — as built), `operations/`, `design-specs/` (dated history). `docs/README.md` is the index.

`docs/architecture/TECHNICAL_SPEC.md` (spec, build phases, target layout) · `docs/warehouse/data-dictionary.md` (fields per layer) · `docs/warehouse/athena-migration-roadmap.md` (completed & verified migration from RDS Postgres to Athena + S3 + Glue + Iceberg, PRs #107–#109) · `docs/warehouse/dwh-medallion.md` (the warehouse **as built**: layer map, model DAG, feature catalogue with formulas, the point-in-time lag decision, the incremental-lookback rule, how to add a feature, the SHAP loop, known approximations — the plan doc it replaced is deleted) · `docs/warehouse/rationale/bronze-models-rationale.md` + `docs/warehouse/rationale/silver-staging-models-rationale.md` + `docs/warehouse/rationale/silver-intermediate-models-rationale.md` + `docs/warehouse/rationale/gold-models-rationale.md` (the four layers **as built** — why each model is shaped the way it is, finance terms explained for non-finance readers; the intermediate doc carries the incremental-lookback/warm-up rules and the full-vs-incremental verification recipe; the gold doc carries the cross-sectional transform, the target/leakage contract and the walk-forward fold rule) · `docs/warehouse/rationale/concept-map-rationale.md` (why each XBRL concept is mapped/dropped/ranked in `seeds/concept_map.csv`, with measured coverage) · `docs/warehouse/rationale/selected-features-seed.md` (the SHAP feature-selection loop; why `seeds/selected_features.csv` must exist before any model is trained) · `docs/modeling/modeling-design.md` (Phase 6 entry point: the cross-sectional framing, why `fwd_ret_5d_excess` and not the raw return — SHAP on the raw target collapses onto market-regime columns — why LightGBM, the metrics that replace RMSE, the seven known biases) + `docs/modeling/preprocessing-contract.md` (the one rule: every step must replay against `mart_features` alone; the three deny-lists including the non-stationary-levels argument; keep-the-NaNs) + `docs/modeling/training-and-retraining.md` (purge/embargo and why the naive `fold_id <= k` split leaks; the hand-specified grid; the flat-file registry; three retrain triggers; the two-sided promotion gate) + `docs/modeling/feature-selection-shap.md` (what writes `selected_features.csv`) + `docs/modeling/backtesting.md` (overlapping tranches, cost sweep to a break-even bps, factor attribution, the randomization/signal-lag/deflated-Sharpe checks) · `docs/ingestion/edgar-incremental-ingestion.md` · `docs/operations/training-container.md` (the training image and compose service — host-Postgres networking, bind mounts, non-root, troubleshooting) · `docs/operations/infra-as-code.md` (the Terraform as built: files, resources, bootstrap, `deploy.sh`) · `docs/operations/local-setup.md` (empty machine to backtest) · `docs/paper/paper-trading.md` (Alpaca paper trading, ledger, backtest engines) · `docs/security/risks.md` (security review) · `docs/inference/inference.md` · `docs/mcp/mcp-server-design.md` · `docs/operations/cicd.md` · `docs/ingestion/datasource-framework.md` (ingestion framework as built: registry/factory/feed flow, config reference, rough edges) · `repo_structure.md` (aspirational tree — does not match `src/`).

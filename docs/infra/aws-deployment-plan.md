# AURUM — AWS Deployment Plan

**Status:** Built and verified end-to-end on AWS — **Amazon Athena + S3 + AWS Glue + Apache Iceberg (`dbt-athena`)** live, replacing RDS PostgreSQL; all three schedules live
([#73](https://github.com/Analyst-Ninja/aurum/issues/73),
[#78](https://github.com/Analyst-Ninja/aurum/issues/78),
[#74](https://github.com/Analyst-Ninja/aurum/issues/74),
[#75](https://github.com/Analyst-Ninja/aurum/issues/75) done)
**Date:** 2026-12-31 (updated from 2026-09-06 / 2026-10-25 after migrating from RDS Postgres to Athena + Iceberg)
**Related:** [../operations/infra-as-code.md](../operations/infra-as-code.md) ·
[../operations/training-container.md](../operations/training-container.md) ·
[../operations/cicd.md](../operations/cicd.md) ·
[../modeling/pipeline-runbook.md](../modeling/pipeline-runbook.md)

---

## 1. Why

Phase 6 is built: ingestion → the dbt medallion → `aurum_gold.mart_features` → LightGBM → backtest all run
end to end.

This deployment runs the full stack on AWS on a schedule:

- **Amazon Athena (Engine v3) + S3 + AWS Glue + Apache Iceberg (`dbt-athena`)** host the data lake — landing Snappy Parquet (`aurum_landing`) plus Iceberg `aurum_bronze` / `aurum_silver` / `aurum_gold` databases in `s3://aurum-lake-<account_id>/`. Legacy RDS Postgres (`rds.tf`), DB SSM parameters, and port-5432 security group rules are retained behind `var.rds_enabled = false` for rollback only and are **not provisioned by default**.
- **One image on ECR**, run as **ECS Fargate tasks** for ingestion, dbt and modelling.
- **Step Functions + EventBridge Scheduler** replace manual invocation.
- **Terraform** owns the infrastructure; state in S3, `apply` runs in GitHub Actions on merge to `main` (or locally via `scripts/deploy.sh`) — see [`../operations/cicd.md`](../operations/cicd.md).

Two constraints shape everything below:

1. **This is a personal project, not a platform.** Every choice takes the smaller option.
2. **Budget ceiling: $25/month** (`monthly_budget_usd = 25`). The original ~$20 budget was
   abandoned during the RDS phase (when `db.m7g.large` drove costs to ~$131/mo); migrating to
   Athena + Iceberg eliminated the ~$118/mo database instance and restored steady-state cost
   to **~$13–$16/mo** (see §5).

**Not included in the scheduled chains:** Kafka/MSK, Snowflake, Airflow, automatic promotion, multiple
environments, Multi-AZ, and any scheduled inference or paper trading (`infer decide` and `src/paper` are run on
demand). The MCP server — which also serves the inference decisions via `get_decisions` — is hosted separately on
one small EC2 instance, reached over an SSM port-forward; see `docs/mcp/mcp-server-design.md` (Hosting on EC2).
Terraform for that host is `infra/terraform/mcp_host.tf`.

## 2. Schedules

| State machine | Cron (UTC) | States |
|---|---|---|
| `aurum-daily-market` | `cron(30 22 ? * MON-FRI *)` | `ingest-market` → `dbt` |
| `aurum-semimonthly-edgar` | `cron(0 6 1,15 * ? *)` | `ingest-market` → `ingest-edgar` → `dbt` |
| `aurum-monthly-train` | `cron(0 12 1 * ? *)` | `train` |

**Every ingest is followed by the build that consumes it.** `aurum_gold.mart_features` is only as
fresh as the last `dbt build`, so both ingest machines end in one — putting dbt in front of
a monthly training run instead would leave the marts up to 30 days stale for everything else
that reads them. It always runs strictly *after* the ingest state, so a broken feed never
feeds a green warehouse build.

The EDGAR machine needs its own dbt state rather than borrowing the daily one: this cron
fires on any day of the week, the daily machine is MON-FRI only, so fundamentals landed on a
Saturday the 15th would otherwise sit unbuilt until Monday 22:30 — about 64 hours.

It also ingests **prices first, fundamentals second, build last**. The silver and
intermediate models join fundamentals onto the price panel; building fresh statements
against a stale price history would produce a mart whose two halves are as-of different
dates. Duplicating the market ingest on the 1st and 15th is harmless — both Yahoo feeds
resume from `SELECT MAX(date) GROUP BY symbol`, so the 22:30 run simply picks up whatever
the 06:00 run did not, and on a weekend they return `SUCCESS_NO_DATA`, which is not a
failure.

**dbt runs after every ingest, not on its own cadence.** Twice-monthly builds would in fact
be *safe* — the intermediate models read `window_lookback_days: 900` and rewrite the
trailing `window_rewrite_days: 90`, so a 15-day gap sits at roughly 6× margin inside the
rewrite tail. It was rejected anyway: it would make `aurum_gold.mart_features` lag prices by up to
two weeks between builds, and the marts are meant to be queryable, not a monthly batch
artifact.

The 1st of a month carries all three, ordered along the dependency and not overlapping.

### 2.1 The DAG

The edges below are **data** dependencies, not Step Functions transitions. Ingest states
write landing tables, dbt reads them and builds the medallion, train reads
`aurum_gold.mart_features`. Nothing waits on anything across machines; the ordering holds because
each downstream job runs later in wall-clock and reads whatever is committed by then — and
because every ingest is followed, inside its own machine, by the build that consumes it.

```mermaid
flowchart LR
  subgraph daily["aurum-daily-market · cron(30 22 ? * MON-FRI *)"]
    IM["ingest-market<br/>ohlcv_1d + ohlcv_1min<br/>-f False"] --> DBT["dbt<br/>seed + build<br/>all tests"]
  end

  subgraph semi["aurum-semimonthly-edgar · cron(0 6 1,15 * ? *)"]
    IM2["ingest-market<br/>same feeds, incremental"] --> IE["ingest-edgar<br/>truncate + load ×6<br/>serial, SEC 10 req/s"]
    IE --> DBT2["dbt<br/>seed + build<br/>all tests"]
  end

  subgraph monthly["aurum-monthly-train · cron(0 12 1 * ? *)"]
    TR["train<br/>full → SHAP → narrow<br/>→ compare → backtest"]
  end

  LAND[("S3 + Glue landing<br/>aurum_landing.*")]
  GOLD[("aurum_gold.mart_features<br/>~2.9M × 228 (Iceberg)")]
  REG[("EFS models/<br/>latest-full, latest-narrow")]

  IM --> LAND
  IM2 --> LAND
  IE --> LAND
  LAND --> DBT
  LAND --> DBT2
  DBT --> GOLD
  DBT2 --> GOLD
  GOLD --> TR
  TR --> REG
```

The 1st of a month, the only day all three fire. Wall-clock order follows the dependency —
ingest, then the build that consumes it, then the model that reads the build:

```
06:00-08:00  market → edgar → dbt   prices, then six statement tables, then one build over both
12:00-13:00  train                  reads the marts that build just produced
22:30-23:30  market → dbt           the day's closing prices, and a second build
```

The 06:00 → 12:00 gap is deliberate slack: the market leg plus EDGAR's ~27 minutes plus the
build after them runs roughly two hours, leaving margin before training reads
`aurum_gold.mart_features`. Training at 02:00 — where it sat in the first draft — would have read
fundamentals up to two weeks stale while a fresher set landed four hours later.

### 2.2 The state graph

Same shape for all three machines; only the ECS states differ.

```mermaid
flowchart TD
  S([Start]) --> A["ingest-market<br/>runTask.sync · FARGATE<br/>Timeout 5400s · Retry ×2 60s b2.0"]
  A -->|ok| B["dbt<br/>runTask.sync · FARGATE<br/>Timeout 5400s · Retry ×2 60s b2.0"]
  B -->|ok| OK([Succeed])
  A -.->|"Catch States.ALL"| N
  B -.->|"Catch States.ALL"| N
  N["NotifyFailure<br/>sns:publish → aurum-alerts<br/>$.error.Error, $.error.Cause"] --> F([Fail])
```

`aurum-semimonthly-edgar` is the same graph with three ECS states —
`ingest-market` → `ingest-edgar` (Retry ×1) → `dbt` — every one of them catching to the same
`NotifyFailure`. `aurum-monthly-train` is the same graph with one ECS state (`train`,
Timeout 10800 s, **no
Retry** — a one-hour fit that OOMs does not succeed on a blind second attempt, and it is
the most expensive task in the account).

`NotifyFailure` publishes and then transitions to `Fail`, so a broken job produces **both**
an email and a red execution — never a green one that quietly emailed someone.

### 2.3 Why the ten-state chain collapsed to one task

The original design ran one Fargate task per CLI invocation: ten states for the modelling
loop alone. What ships instead puts the whole logical workflow in each task definition's
`command` — `sh -c "a && b && c"`, which stops at the first non-zero exit, exactly the
semantics the ten-state chain was hand-building with `Next`.

| | Ten states | One task |
|---|---|---|
| Container starts per weekly run | 10 (~40 s PROVISIONING + image pull each) | 1 |
| Passing `<config>_narrow.yaml` between steps | needs the base config on EFS, because the narrow path is *derived* | a file in the same container |
| Failure at step 7 of 8 | resume from step 7 | restart from step 1 (~35 min wasted) |
| Diagnosis | which box went red | read the CloudWatch log stream |

For four scheduled jobs and one operator, that is the right trade. **The one exception is
`dbt` versus `train`**, which stay separate task definitions and separate states: a dbt
failure must never reach `train` — training on a half-built `mart_features` produces a
model that looks fine and is not — and there is no reason to start an 8 vCPU / 32 GB task
to discover dbt is broken.

Everything the ten-state table used to specify still happens, in `tasks.tf`'s `train`
command: `train --version-suffix full`, `evaluate`, `select-features`, the seed copy plus
`dbt seed --select selected_features && dbt build --select mart_feature_summary`,
`train --version-suffix narrow`, `evaluate`, `compare`, `backtest`. The three non-obvious
constraints are unchanged and still hold:

- **`--version-suffix` is required, not cosmetic.** Both fits run on the same day from the
  same image, so `version_id()` — `{date}-{git short sha}` — produces the same id for both,
  and the narrowed run would overwrite the baseline it is meant to be compared against. The
  flag also publishes `models/latest-full` and `models/latest-narrow`, which is how the
  later steps name their inputs.
- **The base config lives on EFS, not in the image.** `select-features` writes the generated
  `<config>_narrow.yaml` beside the base config, at a derived path. Keeping the base config
  at `/app/models/configs/` puts the generated sibling on EFS with no code change.
- **The seed is written directly into the dbt project directory**, and `dbt seed` precedes
  `dbt build --select mart_feature_summary`, because the mart reads the seeded Iceberg table
  rather than the CSV.

**Promotion stays manual.** `compare` writes `comparison.json` with a `narrowed_wins`
verdict and promotes nothing, which matches
[training-and-retraining.md](../modeling/training-and-retraining.md) — the two-sided gate
is a judgement call.

`models/latest` **does** move: `save_run` repoints it on every train, so after the narrowed
fit it points there whether or not that fit won. `latest` means "most recently trained",
not "blessed"; `latest-full` and `latest-narrow` are the names that carry meaning. The
automated loop also does **not** commit `selected_features.csv` back to git the way the
manual runbook does — it lives on EFS, and you copy it into the repo by hand if you keep
the narrowed model.

### 2.4 EDGAR truncates before it loads

The EDGAR configs are `full_load: true`, carry no `watermark_group_by`/
`watermark_date_column`, and their `cols_for_pk` is `(SYMBOL, QTR, CONCEPT)` with no date
column — so `-f False` has nothing to resume from and every run re-pulls the full history.
`Database.write_data` uses `to_sql(if_exists="append")` with no unique index on `MD5_HASH`,
so a second run duplicated every row: ~1.9M each time, growing linearly. Twice a month is
~45M junk rows a year. Bronze deduplicates downstream so the warehouse stayed correct, but
the landing tables did not.

`python -m src.ingestion.truncate -c <config>` empties the config's landing table first,
making it match the contract the config already declares: one full snapshot per run. A
missing table is a no-op, so the first run is unaffected.

It runs **per config, immediately before that config's load**, not once for all six up
front. A failure halfway through then leaves at most one table empty rather than all six —
which matters because the 22:30 dbt build would otherwise turn a 06:00 EDGAR failure into a
mart with no fundamentals at all.

## 3. Architecture

```
EventBridge Scheduler (3 crons) → Step Functions (3) ──runTask.sync──▶ ECS Fargate
                                       │ Catch → SNS → email              (default VPC, public
                                                                           subnets, SG no ingress)
                                                                                │
                               S3 data lake + Glue + Athena Engine v3 ◀────────┤
                                          EFS /app/models, /app/data ◀─────────┤
                                          Yahoo / SEC ◀──── IGW, no NAT ───────┘
```

`runTask.sync` waits for the task and fails the state on a **non-zero container exit**,
which is what makes #72's exit-code fix load-bearing: `src/ingestion/cli.py` turns a
swallowed feed exception into `exit 1`, without which a broken feed would record a green
execution. `.sync` also needs `events:PutRule`/`PutTargets`/`DescribeRule` on the managed
`StepFunctionsGetEventsForECSTaskRule` — omitting it is the most common reason a state
fails with `AccessDeniedException` before the task ever starts.

No state supplies `ContainerOverrides`. Each task definition's own `command` *is* the
workflow (§2.3); overriding it from ASL would put the pipeline in two places at once.

**On-demand `FARGATE` throughout, not Spot.** The original plan put ingest and dbt on Spot;
at under a dollar a month of Fargate spend against a ~$122 bill, Spot saves cents and adds
an interruption failure mode to a state that is waiting synchronously.

All four task definitions run the **same image** from one ECR repo, differing only in `command`,
cpu/memory, and which env and secrets they receive.

## 4. What was deliberately not built

| Instead of | Do | Why |
|---|---|---|
| Custom VPC + 4 subnets + IGW + route tables | **Default VPC**, two `data` lookups | ~20 resources → 2 data blocks. The security groups do the real work either way |
| NAT Gateway (**$32/mo**) | Tasks in the default public subnets with `assignPublicIp` | Egress out the IGW is free. `sg-tasks` has zero ingress rules, so the public IP is egress-only in practice |
| 4 interface VPC endpoints (**$29/mo**) | Nothing. Only the free S3 gateway endpoint | They exist to avoid NAT data charges; with no NAT they are pure cost |
| 7 Terraform modules | One flat set of `.tf` files | Modules earn their keep on reuse. There is no reuse |
| A `bootstrap/` Terraform project for the state bucket | Two `aws` CLI commands, documented | A whole sub-project for one bucket |
| DynamoDB lock table | S3 native locking (`use_lockfile = true`, TF ≥ 1.10) | One operator, one laptop |
| Secrets Manager (**$0.40/secret/mo**) | SSM Parameter Store `SecureString` | Free. Costs managed rotation, which nothing here needs |
| Per-layer CloudWatch alarms | One SNS topic + a Step Functions `Catch` | The requirement is "email me when a job breaks" |
| Always-on RDS Postgres (`db.m7g.large`, ~$118/mo) | **Amazon Athena + S3 + Glue + Iceberg** (`rds_enabled = false`) | Pay-per-query serverless warehouse eliminates idle DB spend and disk/CPU-credit exhaustion |
| Migrating the local warehouse with `pg_dump` | S3/Glue starts empty; a one-off backfill rebuilds it from source | The sources are still there |

## 5. Cost

Migrating from RDS (`db.m7g.large`, ~$118/mo) to **Amazon Athena Engine v3 + S3 + AWS Glue +
Apache Iceberg** dropped the steady-state bill from **~$131/mo** to **~$13–$16/mo**, and
`monthly_budget_usd` is lowered to **`25`**.

*(Historical note: the original ~$20/mo budget was abandoned on 2026-09-06 during the RDS phase
because a burstable `db.t4g.micro` hit zero `CPUCreditBalance` and throttled, forcing a move to
`db.m7g.large`. Moving to serverless Athena removed the instance altogether.)*

| Item | ~USD/mo |
|---|---|
| EC2 `t3.micro` MCP host (optional, `mcp_enabled = true`) | ~9.00 |
| Athena Engine v3 scans ($5/TB; 20 GB pipeline / 1 GB MCP cutoffs) | ~1.00–2.00 |
| S3 data lake (`aurum-lake-<account_id>`, lifecycle rules) + Glue catalog | ~0.50–1.50 |
| EFS (~5 GB, IA after 7 days) | 1.00 |
| ECR (one image, 3 tags retained per lineage) | 0.75 |
| Fargate on-demand — daily ingest + dbt, semi-monthly EDGAR, monthly train | 1.30 |
| CloudWatch Logs (7-day retention) | 0.50 |
| Step Functions, Scheduler, SNS, SSM, S3 state | ~0.05 |
| **Total (with MCP host)** | **~13–16** |

The legacy RDS configuration remains in `infra/terraform/rds.tf` behind `var.rds_enabled = false`
(default off). Enabling it temporarily for rollback requires raising `monthly_budget_usd` (e.g.
`150`) because `db_instance_class` still defaults to non-burstable `db.m7g.large`.

### Network exposure

With `rds_enabled = false`, **there is no database listening on port 5432** — no public DB IP and
no port-5432 security group rules are provisioned. Access to the data lake (`aurum-lake-<account_id>`),
Glue Data Catalog, and Athena workgroups is governed strictly by IAM:

- `aurum-ecs-task` has Athena (`aurum-pipeline`), Glue CRUD on the four `aurum_*` databases, and
  S3 read/write on the data lake bucket.
- `aurum-mcp` (EC2) has read-only Athena (`aurum-mcp-readonly`), Glue read-only on `aurum_gold`
  and `aurum_silver` only, S3 read-only on `warehouse/aurum_{gold,silver}/*`, S3 read/write on
  `athena-results/mcp/*`, and S3 read on `artifacts/runs/*`.
- The MCP host has zero ingress rules and is reached only via SSM Session Manager port-forward.

*(The previous public `0.0.0.0/0` port-5432 ingress rule in `main.tf` applies only if
`var.rds_enabled = true`.)*

## 5.1 What the first apply actually found

Applied 2026-09-06 to account `851459781998`, `us-east-1`: **32 resources**. Four things
differed from the plan, all of them discovered rather than predicted.

**SEC does not block the Fargate IP.** This was the single largest unknown, carried as a gate
in #74 and inherited from `operations/infra-as-code.md` §1, which asserted "SEC blocks cloud
IPs — this stays a local process by design". That statement was never measured and is wrong
here. Probed from a Fargate task, egress IP `32.198.113.156`, with the honest `SEC_USER_AGENT`
from SSM:

| Endpoint | Result |
|---|---|
| `www.sec.gov/cgi-bin/browse-edgar` | **200**, 16,501 bytes |
| `data.sec.gov/submissions/CIK0000320193.json` | **200**, 164,121 bytes |
| `data.sec.gov/api/xbrl/companyconcept/…` | **200**, 2,252 bytes |

What SEC enforces is the honest `User-Agent` and the 10 req/s cap, both of which the ingestion
framework already respects. The EDGAR state machine in #75 is therefore built as
designed, with no local fallback.

**One subnet per AZ, not every subnet.** This account's default VPC has **11** subnets — two in
five of the six AZs. EFS permits exactly one mount target per availability zone, so the first
apply would have got partway through and died with `MountTargetConflict`. The `aws_subnets` data
source now filters on `default-for-az`, giving six.

**`engine_version = "17"` resolved to 17.9.** The major-only pin behaved as intended: no exact
minor to drift against `auto_minor_version_upgrade`.

**The task definitions had to be applied twice.** `var.image_tag` used to default to `latest`,
and ECR had no such tag. It never would have: `aws_ecr_repository.aurum` is `IMMUTABLE`, so a
floating tag cannot be re-pointed and `make push` deliberately pushes SHA-only. A task
definition referencing it fails the pull with
`CannotPullContainerError: ... aurum:latest: not found`, after seven retries.

The default is now **removed**, with a `validation` block that rejects `latest` outright.
Every apply passes the tag: `terraform apply -var="image_tag=$(git rev-parse --short HEAD)"`,
which is the line `make push` prints when it finishes. Push first, then apply — a tag that is
not in ECR yet plans fine and fails at run time.

### Verified by hand

| Check | Result |
|---|---|
| `dbt debug` on Fargate → RDS, credentials from SSM only | **All checks passed**, exit 0 |
| Image pull with `assignPublicIp=ENABLED`, no NAT | works |
| `/app/models` and `/app/data` are separate directories | confirmed — two EFS access points |
| EFS bootstrap wrote the base config and seed | `/app/models/configs/`, `/app/models/seeds/` |
| RDS `publicly_accessible` / `deletion_protection` | `False` / `True` |

## 6. Constraints found in the code

These are not preferences; each one breaks the deployment if ignored.

| # | Constraint | Consequence |
|---|---|---|
| 1 | `.dockerignore` excludes `src/transformation/` | The existing image **cannot run dbt**. The exclusion must go |
| 2 | The `dbt` dependency group cannot install under `--no-build` — `dbt-core-experimental-parser` is sdist-only (`pyproject.toml` comment) | The image needs a second `uv sync` layer without `--no-build`. CI's install path stays as it is |
| 3 | `dbt_packages/` is gitignored (`src/transformation/aurum_dwh/.gitignore:5`) | It is not in the build context; `dbt deps` must run at image build time |
| 4 | No `profiles.yml` exists in the repo | The image needs one templated on env vars, kept **outside** the dbt project dir so host runs still use `~/.dbt/profiles.yml` |
| 5 | `models/latest` is a symlink repointed with `os.replace`; `data/training` is a Parquet cache | Both need POSIX semantics → **EFS**, not S3. No registry rewrite |
| 6 | The image carries no `.git` | `AURUM_GIT_SHA` must be injected, or every run stamps `{date}-unknown` and overwrites the previous version |
| 7 | `BaseFeed.run()` swallows exceptions and reports `execution_status: FAILED` in a dict; `run_feed()` discards that dict and `cli.main()` ignores the return | **A failed feed exits 0.** Step Functions would record a green run. Must be fixed before anything is scheduled |
| 8 | Shared Athena env var names are fixed: `AWS_REGION`, `AURUM_LAKE_BUCKET`, `AURUM_ATHENA_WORKGROUP`, `AURUM_ATHENA_STAGING_DIR`, `AURUM_GLUE_CATALOG`, `AURUM_ATHENA_DB_{LANDING,BRONZE,SILVER,GOLD}`, plus `SEC_USER_AGENT` and `AURUM_GIT_SHA` | `src/utils/env.py` uses `load_dotenv`, which does not override real process env — so ECS-injected values win with **no code change** |
| 9 | Training needs ≥12 GB; 8 GB is OOM-killed with exit 137 ([training-container.md](../operations/training-container.md) §5) | The train task gets 8 vCPU / 32 GB. Unrelated to the DB instance size |
| 12 | `ModelParams.num_threads` defaults to 4, tuned for an Apple Silicon laptop's performance cores | Fargate vCPUs are homogeneous, so an 8 vCPU task pinned to 4 threads wastes half of what it pays for. The train task sets `AURUM_NUM_THREADS=8` |
| 10 | `seeds/selected_features.csv` is committed | The first training run needs no prior SHAP pass |
| 11 | The EDGAR configs have no watermark columns and `Database.write_data` appends with no unique index on `MD5_HASH` | **Every EDGAR run duplicates ~1.9M rows.** `python -m src.ingestion.truncate` runs before each config's load (§2.4). Discovered in Part 3, fixed in Part 4 |

`infra-as-code.md` §1 currently records two non-goals this plan contradicts — "no cloud provider (no
AWS/GCP footprint in v2)" and "EDGAR producer host … SEC blocks cloud IPs — this stays a local
process by design". Both are superseded by this document; the EDGAR one carries a verification gate
in Part 3 rather than being waved away, and the measurement came back 200.

---

## 7. Part 1 — Image and ingestion exit code

Rename `docker/modeling.Dockerfile` → **`docker/aurum.Dockerfile`**. New `docker/entrypoint.sh` and
`docker/dbt/profiles.yml`. Edit `.dockerignore`, `docker-compose.modeling.yml`,
`src/ingestion/runner.py`, `src/ingestion/cli.py`, `docs/operations/training-container.md`,
`CLAUDE.md`.

- `.dockerignore` — drop the `src/transformation/` line.
- Dockerfile — keep the existing `uv sync --locked --no-build --group modeling --no-install-project`
  layer (fast, cached, mirrors CI), add a second
  `uv sync --locked --group dbt --group modeling --no-install-project` **without** `--no-build`.
  Copy all of `src/` and `docker/`. Run `dbt deps` at build time (constraint 3).
- `ENV DBT_PROFILES_DIR=/app/docker/dbt`. The profile targets Amazon Athena (`type: athena`,
  `s3_data_naming: schema_table_unique`, `work_group: aurum-pipeline`, `threads: 4`), templating
  `AURUM_ATHENA_STAGING_DIR`, `AURUM_LAKE_BUCKET`, `AWS_REGION`, `AURUM_GLUE_CATALOG`, and
  `AURUM_ATHENA_DB_BRONZE`.
- `docker/entrypoint.sh` — dispatch on the first argument: `ingest` → `python -m src.ingestion.cli`,
  `dbt` → `cd` to the project dir then `dbt`, `model` → `python -m src.modeling.cli`. Anything else
  is `exec`'d verbatim so `sh` and `--help` still work.
  `ENTRYPOINT ["/app/docker/entrypoint.sh"]`, `CMD ["model", "--help"]`.
- **Exit code** — `run_feed()` returns the metrics dict; `main()` exits 1 on
  `execution_status == "FAILED"` only. `SUCCESS_NO_DATA` is a market holiday, not a failure.
  `BaseFeed.run()`'s swallowing contract is unchanged. Tests go in a new `tests/ingestion/` package —
  `tests/` currently holds only `tests/modeling/`.
- **Breaking change** — the entrypoint no longer defaults to the modelling CLI, so every documented
  `run --rm trainer train …` becomes `run --rm trainer model train …`. Compose,
  `training-container.md` and the docker block in `CLAUDE.md` are updated in the same change.

**Verify:** build the image; against local Postgres run `dbt debug`, an incremental `ingest`, and a
smoke `model train`. `uv run ruff check src/ main.py` and `uv run pytest tests/ -v` pass.

## 8. Part 2 — Terraform

The state bucket is created once, by hand:

```bash
aws s3 mb s3://aurum-tfstate-<account-id>
aws s3api put-bucket-versioning --bucket aurum-tfstate-<account-id> \
  --versioning-configuration Status=Enabled
```

```
infra/terraform/
├── main.tf        # default VPC + subnets (data), SGs, ECR, EFS + access points, S3 artifacts, ECS cluster, logs, IAM
├── athena.tf      # S3 data lake bucket, 4 Glue databases, 2 Athena Engine v3 workgroups
├── rds.tf         # legacy RDS Postgres (gated behind var.rds_enabled = false)
├── tasks.tf       # 4 task definitions
├── sfn.tf         # 3 state machines, 3 schedules, SNS, budget
├── mcp_host.tf    # EC2 MCP host (t3.micro, IAM-scoped read-only Athena)
├── variables.tf   # region, rds_enabled, monthly_budget_usd, sec_user_agent, alert_email, image_tag, mcp_image_tag
├── outputs.tf
├── versions.tf    # provider pins + S3 backend with use_lockfile = true
└── .gitignore     # *.tfstate*, *.tfvars, .terraform/
```

`.github/workflows/terraform.yml` already path-filters on `infra/terraform/**` and runs `fmt -check`,
`init -backend=false`, `validate` and `tflint` — it starts doing real work with no edit to CI.

- **Network** — `data "aws_vpc" "default"` and `data "aws_subnets"`. Two security groups: `sg-tasks`
  (no ingress, all egress) and `sg-data` (2049 for EFS from `sg-tasks`; port 5432 rules only when
  `var.rds_enabled = true`).
- **Athena / S3 / Glue (`athena.tf`)** — S3 bucket `aurum-lake-<account_id>` (public access blocked,
  SSE-S3 AES256, lifecycle: `athena-results/` 7d, `athena-unload/` 1d, abort incomplete multipart
  uploads 7d); 4 Glue databases (`aurum_landing`, `aurum_bronze`, `aurum_silver`, `aurum_gold`);
  2 Athena Engine v3 workgroups with `enforce_workgroup_configuration = true`: `aurum-pipeline`
  (20 GB scan cutoff) and `aurum-mcp-readonly` (1 GB scan cutoff).
- **RDS (legacy, `rds.tf`)** — gated behind `var.rds_enabled = false`; not provisioned by default.
- **SSM `SecureString`** — `/aurum/sec_user_agent` (always). DB credentials (`/aurum/db_username`,
  `/aurum/db_password`, `/aurum/mcp_username`, `/aurum/mcp_password`) are created only when
  `var.rds_enabled = true`.
- **ECR** — repo `aurum`, scan on push, lifecycle keeping the last 3 `mcp-<sha>` and the last 3 other tagged images; untagged entries are never counted. Images are built with `--provenance=false --sbom=false` so each push is one manifest (GH-105).
- **EFS** — encrypted, mount targets in the default subnets, one access point at `uid/gid 1000`
  (matching the image's `aurum` user), `root_directory /aurum`, IA after 7 days.
- **ECS** — cluster `aurum` with `FARGATE` and `FARGATE_SPOT`; log group `/ecs/aurum`, 7-day
  retention; an execution role (task-execution policy + `ssm:GetParameters` scoped to the two
  parameter ARNs) and a task role (EFS mount/write, `sns:Publish`).
- **Task definitions** — one image, EFS mounted at `/app/models` and `/app/data`, shared Athena env
  (`AWS_REGION`, `AURUM_LAKE_BUCKET`, `AURUM_ATHENA_WORKGROUP`, `AURUM_ATHENA_STAGING_DIR`,
  `AURUM_GLUE_CATALOG`, `AURUM_ATHENA_DB_{LANDING,BRONZE,SILVER,GOLD}`), `AURUM_GIT_SHA`,
  `AURUM_ARTIFACTS_BUCKET`, and `SEC_USER_AGENT` from SSM (`HOST`/`PORT`/`AURUM_USERNAME`/
  `AURUM_PASSWORD` only when `rds_enabled = true`):

  | Task definition | cpu / memory | capacity |
  |---|---|---|
  | `aurum-ingest-market` | 2048 / 8192 | On-demand |
  | `aurum-ingest-edgar` | 1024 / 4096 | On-demand |
  | `aurum-dbt` | 2048 / 4096 | On-demand |
  | `aurum-train` | 8192 / 32768 | On-demand |
- A `Makefile` target: `make push TAG=$(git rev-parse --short HEAD)` — ECR login,
  `docker build --platform linux/amd64`, tag, push. The platform flag is mandatory on Apple silicon.

**Verify:** `terraform fmt -check -recursive`, `terraform validate`, `tflint --recursive`, then apply.

## 9. Part 3 — Push, run each task by hand, backfill

Nothing is scheduled yet. Each task is invoked with `aws ecs run-task` and
`assignPublicIp=ENABLED` — without it the task cannot reach ECR and hangs in `PROVISIONING`, because
there is no NAT.

1. `dbt debug` — proves RDS reachability, the SSM-injected credentials, the profile and the SGs.
2. `ingest yahoo/ohlcv_1d -f False` over a short window — proves egress works with no NAT.
3. **EDGAR smoke gate** — one config, small window. If SEC returns 403, the Fargate address range is
   blocked: keep the EDGAR leg running locally against the RDS endpoint and skip that state machine
   in Part 4. Everything else proceeds either way. **Measured: it returns 200** (§5.1), so the state
   machine was built as designed.
4. **Backfill, attended** — Yahoo full load (503 symbols, 2000 → today, ~2.9 M rows) → the 6 EDGAR
   configs serially, respecting the 10 req/s cap → `dbt seed` → `dbt build` (the slow one; watch
   `FreeStorageSpace` and `CPUCreditBalance`) → first `train --version-suffix full`, `evaluate`,
   `backtest`. Also copy the base config and the seed CSV onto EFS under `/app/models/configs/`
   and `/app/models/seeds/`, which §2.1 depends on.

**Accept when** `aurum_gold.mart_features` holds ~2.9 M rows across 503 symbols, `dbt test` gives the
documented result (**all tests pass, 2 warn on the known outliers, 0 error**), and one `models/<date>-<sha>/` exists with `metrics.json`
and `backtest/summary.json` — carrying a real sha, not `unknown`.

## 10. Part 4 — Schedules, alerts, documentation (built)

`infra/terraform/sfn.tf` — three `aws_sfn_state_machine`, three `aws_scheduler_schedule`
(`flexible_time_window { mode = "OFF" }`, `schedule_expression_timezone = "UTC"`), two IAM
roles, the SNS email subscription and the budget. New variables `alert_email` (no default — an unset address means failures are silent) and
`monthly_budget_usd` (default **25** for the Athena + Iceberg stack; raise to e.g. 150 while
`rds_enabled = true`).

`aws_iam_role.aurum-sfn` carries `ecs:RunTask` on the four task definitions conditioned on
`ecs:cluster`, `ecs:StopTask`/`DescribeTasks` on `*` (task ARNs are generated at run time),
`iam:PassRole` on both task roles, the `StepFunctionsGetEventsForECSTaskRule` grant, and
`sns:Publish`. `aws_iam_role.aurum-scheduler` carries only `states:StartExecution` on the
three machines.

`aws_budgets_budget.aurum-monthly` is **$25** (lowered from $150 after migrating off RDS
`db.m7g.large`; see §5). It notifies at 80 % `ACTUAL` and 100 % `FORECASTED`.

**The SNS email subscription lands as `pending confirmation`.** Terraform cannot click the
link. Until someone does, every failure is silent.

### 10.1 Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| State fails instantly, `AccessDeniedException` on `events:PutRule` | `.sync` needs the managed `StepFunctionsGetEventsForECSTaskRule` grant | It is in `data.aws_iam_policy_document.sfn`; check the role actually attached |
| Task stuck in `PROVISIONING` until timeout | no public IP, and there is no NAT to fall back on | `AssignPublicIp = "ENABLED"` in `local.sfn_network` |
| Execution green, but no data landed | a feed swallowed its exception | `src/ingestion/cli.py` exits 1 on `execution_status == "FAILED"` — verify the image is new enough to carry it |
| `train` exits 137 | OOM; 8 GB is not enough for a 2.9M × 228 panel | the task definition is 8 vCPU / 32 GB ([training-container.md](../operations/training-container.md) §5) |
| `ingest-market` exits 137 with a bare `Killed` right after "Writing data" | a **first load**, not an increment: the landing table does not exist, so `get_watermarks` returns `{}` and the feed pulls 503 symbols from 2000 to today. The task is sized for daily increments | back-fill once with `run-task --overrides '{"cpu":"4096","memory":"30720",…}'`, one feed at a time; after that the watermark exists and the nightly run fits. `write_data` chunks at 50k rows, which bounds the batch but not the pull |
| `dbt build` fails with `Query exhausted resources` or `BYTES_SCANNED_LIMIT_EXCEEDED` | Athena workgroup cutoff hit (`aurum-pipeline` is 20 GB; `aurum-mcp-readonly` is 1 GB) | Inspect query execution ID in Athena console; narrow partitions/window or adjust cutoff in `athena.tf` |
| `AccessDeniedException` on Athena/Glue/S3 | Task or MCP role lacks scoped permission on a database/prefix | Check `main.tf` (`aurum-ecs-task`) or `mcp_host.tf` (`aurum-mcp` is limited to `aurum_gold`/`aurum_silver` and `athena-results/mcp/*`) |
| SEC returns 403 | `SEC_USER_AGENT` unset or dishonest | it is on **every** task, not just EDGAR — `yahoo/ohlcv.py` scrapes the S&P 500 universe from Wikipedia, which also refuses anonymous traffic |
| `models/latest` missing | no train has run against this EFS filesystem yet | run `aurum-monthly-train` once by hand |
| dbt profile not found | `DBT_PROFILES_DIR` or the working directory | the entrypoint `cd`s to `/app/src/transformation/aurum_dwh`; profiles come from `docker/dbt/` |
| Model version stamped `{date}-unknown` | the image carries no `.git` | `AURUM_GIT_SHA = var.image_tag` — apply with `-var="image_tag=$(git rev-parse --short HEAD)"` |
| `CannotPullContainerError: ... not found` after 7 retries | the task definition names a tag that is not in ECR — classically `latest`, which an IMMUTABLE repository never has | `make push`, then apply with the short SHA it printed. `var.image_tag` has no default and rejects `latest` |
| `CannotPullContainerError: ... aurum:<sha>: not found` hours after a deploy that pushed `<sha>` | the ECR lifecycle policy expired it: before GH-105, rule 2 was `tagStatus = any` and counted the untagged buildx attestation/platform children of the later `mcp-<sha>` push | fixed by GH-105; to recover, re-run the Terraform workflow — `deploy.sh` re-pushes a missing tag |
| EDGAR row counts doubling | an image predating the truncate step | §2.4 |
| A failure produced no email | the SNS subscription is still `pending confirmation` | click the link once |

## 11. Verification

```bash
# infrastructure
cd infra/terraform && terraform fmt -check -recursive && terraform validate && tflint --recursive

# image
docker build --platform linux/amd64 -f docker/aurum.Dockerfile -t aurum:$(git rev-parse --short HEAD) .
docker run --rm aurum:local model --help && docker run --rm aurum:local dbt --version

# repo gates, unchanged
uv run ruff check src/ main.py && uv run pytest tests/ -v

# one task, by hand
aws ecs run-task --cluster aurum --task-definition aurum-dbt --launch-type FARGATE \
  --network-configuration "awsvpcConfiguration={subnets=[$SUBNETS],securityGroups=[$SG_TASKS],assignPublicIp=ENABLED}" \
  --overrides '{"containerOverrides":[{"name":"aurum","command":["dbt","debug"]}]}'

# state machines — all three schedules present and ENABLED
aws scheduler list-schedules --query 'Schedules[].{Name:Name,State:State}' --output table

# force one execution of each; each must end SUCCEEDED
for m in daily_market semimonthly_edgar monthly_train; do
  aws stepfunctions start-execution \
    --state-machine-arn "$(terraform output -raw sfn_${m}_arn)"
done

# EDGAR truncate: run the machine TWICE and confirm the count does not double
aws athena start-query-execution --work-group aurum-pipeline \
  --query-string "SELECT count(*) FROM aurum_landing.income_stmts_quarterly"

# failure path — break it on purpose, do not assume. The execution must end FAILED
# *and* an email must arrive.
aws ecs run-task --cluster aurum --task-definition aurum-dbt --launch-type FARGATE \
  --network-configuration "$(terraform output -raw run_task_network_configuration)" \
  --overrides '{"containerOverrides":[{"name":"aurum","command":["sh","-c","exit 1"]}]}'

# warehouse correctness, with local AWS creds + Athena env vars in .env
cd src/transformation/aurum_dwh && uv run --group dbt dbt test    # all tests, 2 warn on documented outliers, 0 error
aws athena start-query-execution --work-group aurum-pipeline \
  --query-string "SELECT count(*), count(distinct symbol), max(date) FROM aurum_gold.mart_features"
```

**Done when** a full week of daily runs plus the 1st-of-month EDGAR and training runs completes
green unattended, `aurum_gold.mart_features` advances with nobody typing anything, two consecutive
EDGAR runs leave the landing row counts flat, a new `models/<date>-<sha>-full/` and
`…-narrow/` appear with `metrics.json`, `comparison.json` and `backtest/summary.json`, a
deliberately broken job ends `FAILED` **and** produces an email, and month-to-date cost tracks
under `monthly_budget_usd` (`25`).

## 12. Risks

| Risk | Mitigation |
|---|---|
| Runaway Athena scan cost | Enforced workgroup cutoffs (`aurum-pipeline` 20 GB, `aurum-mcp-readonly` 1 GB) with `enforce_workgroup_configuration = true` |
| Stale transient `UNLOAD` or query result objects in S3 | `src/modeling/data/loader.py` deletes `athena-unload/<uuid>/` in `finally:`; bucket lifecycle expires `athena-unload/` (1d), `athena-results/` (7d), and incomplete multiparts (7d) |
| SEC 403s the Fargate address | Measured in Part 3: it does not (§5.1). Fall back to running EDGAR locally if that ever changes |
| Task stuck in `PROVISIONING` | Missing `assignPublicIp=ENABLED` — there is no NAT to fall back on |
| The backfill is far slower than it is locally | Expected, and it is one-off. Run it attended |
| Spot interruption kills a run | Not applicable — everything runs on-demand Fargate (§3) |
| The dbt group breaks the image build | The second sync layer drops `--no-build`; CI's install path is untouched |
| A model version stamps as `{date}-unknown` | `AURUM_GIT_SHA = var.image_tag` on the modelling tasks |
| The entrypoint change breaks documented commands | Compose and both docs are updated in the same change as the Dockerfile |
| Legacy RDS needed for rollback | `rds.tf`, DB SSM params, and port-5432 SG rules stay gated behind `var.rds_enabled = false` |

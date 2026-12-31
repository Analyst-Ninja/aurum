# AURUM — Amazon Athena + Apache Iceberg Migration Roadmap

**Status:** Completed & Verified on AWS (Dec 2026 — PRs #107, #108, #109)  
**Live Stack:** Amazon Athena (Engine v3 / Trino) + Amazon S3 + AWS Glue Data Catalog + Apache Iceberg + `dbt-athena>=1.9.0` (locked `1.11.3`)  
**Goal:** End-to-end replacement of RDS Postgres (`db.m7g.large`, ~$118/mo) so RDS can be decommissioned (`rds_enabled = false`), eliminating disk-full and `work_mem` spill failures while preserving 100% medallion, ML, inference, and MCP parity.  
**Related:** [`dwh-medallion.md`](dwh-medallion.md) · [`data-dictionary.md`](data-dictionary.md) · [`../infra/aws-deployment-plan.md`](../infra/aws-deployment-plan.md) · [`../mcp/mcp-server-design.md`](../mcp/mcp-server-design.md) · [`../operations/cicd.md`](../operations/cicd.md)

> **Status: Completed & Verified on AWS (Dec 2026)**
>
> All four subsystems are merged, deployed, and verified end-to-end on AWS. Legacy RDS (`rds.tf`) is gated behind `var.rds_enabled = false` (not provisioned by default) and the monthly budget guardrail is lowered to `$25`.
>
> - **PR #107** (`3d612f5`) — Migrated ingestion (`AthenaDataSource`), dbt medallion (`dbt-athena` + Apache Iceberg), modeling/inference/MCP (`src/utils/athena.py`), Terraform (`athena.tf`, `var.rds_enabled = false`), Docker, and CI/CD.
> - **PR #108** (`80b58fb`) — Replaced `coalesce(..., "")` with conditional `db_host` in `mcp_host.tf` so Terraform applies cleanly when `rds_enabled = false`.
> - **PR #109** (`f044165`) — Clamped sliding-window `sqrt(avg(...))` inputs (`parkinson_vol_21d`, `downside_dev_21d`) in `int_technicals_daily.sql` with `greatest(..., 0e0)` against IEEE 754 subtraction drift in Trino.
>
> **Verified Live AWS Results:**
> - `aurum_gold.mart_stock_screener`: **492 rows** in **5.7s**
> - `aurum_gold.mart_training_set`: **2,882,284 rows** in **95.7s**
> - `aurum_gold.mart_feature_summary`: **2,882,284 rows** in **19.4s**
> - `dbt build` tests on `int_technicals_daily+`: **`PASS=45 WARN=2 ERROR=0`** (the 2 warnings are documented real-data outliers on `price_to_earnings` and `net_margin`)
> - Modeling: **`20261231-c77acd9-narrow`** trained from Athena `UNLOAD` Parquet and exported to S3
> - MCP: live on EC2 (`aurum-mcp-readonly`, 1 GB scan cutoff) serving `aurum_gold`/`aurum_silver` queries and `get_decisions` / `score_symbols`

---

## 1. Executive Summary & Live Architecture

AURUM previously stored raw landing tables and the full bronze/silver/gold medallion inside a single Amazon RDS PostgreSQL 17 instance (`db.m7g.large`, 100 GB gp3). That instance accounted for roughly 90% of the monthly AWS bill and imposed hard single-node memory/disk ceilings (evidenced by the 2026-09-06 out-of-disk failure on `mart_training_set` during `work_mem` temp-file spills).

This roadmap records the completed serverless lakehouse built on Amazon S3, AWS Glue Data Catalog, Apache Iceberg, and Amazon Athena Engine v3 (Trino), managed through `dbt-athena`. The sections below preserve the implementation contract and verification record.

### 1.1 Target Architecture

```mermaid
flowchart LR
    subgraph ing["Ingestion (ECS Fargate)"]
        YF["Yahoo OHLCV (ohlcv_1d, ohlcv_1min)"]
        ED["EDGAR Statements (6x configs)"]
    end

    subgraph lake["S3 Data Lake + AWS Glue Catalog"]
        LAND["landing/ - External Parquet (Glue: aurum_landing)"]
        BR["warehouse/aurum_bronze/ - Iceberg (Glue: aurum_bronze)"]
        SI["warehouse/aurum_silver/ - Iceberg (Glue: aurum_silver)"]
        GO["warehouse/aurum_gold/ - Iceberg (Glue: aurum_gold)"]
    end

    subgraph tx["Transform (dbt-athena)"]
        DBT["dbt seed + dbt build (workgroup: aurum-pipeline)"]
    end

    subgraph consumers["Consumers"]
        TR["src/modeling - UNLOAD Parquet to cache, LightGBM, SHAP, backtest"]
        INF["src/inference - single-day SELECT mart_features, BUY/SELL/HOLD"]
        MCP["src/mcp on t3.micro EC2 (SSM port-forward, workgroup: aurum-mcp-readonly)"]
    end

    ART["S3 aurum-artifacts-acct (models and reports)"]

    YF --> LAND
    ED --> LAND
    LAND --> DBT
    DBT --> BR --> SI --> GO
    GO --> TR
    TR --> ART
    GO --> INF
    ART --> INF
    GO --> MCP
    SI --> MCP
    ART --> MCP
```

### 1.2 Monthly Cost Breakdown

| Component | Before (RDS Postgres) | After (Athena + Iceberg, `rds_enabled = false`) | Notes |
|---|---:|---:|---|
| Warehouse DB / Storage | ~$118.00 | ~$0.06 | `db.m7g.large` 100 GB gp3 replaced by ~2 GB Snappy Parquet on S3 Standard |
| AWS Glue Data Catalog | $0.00 | $0.00 | Free tier covers up to 1M objects and 1M requests/month |
| Athena Compute | $0.00 | ~$0.60–$1.50 | ~100–150 GB/mo scanned at $5/TB across daily `dbt build`, semi-monthly EDGAR, monthly `UNLOAD`, and MCP (< $3/mo with 5× headroom) |
| EC2 MCP host (`t3.micro`) | ~$9.00 | ~$9.00 | Optional (`mcp_enabled = false` drops total to ~$4–$7/mo) |
| ECS Fargate / EFS / ECR / S3 artifacts | ~$3.00 | ~$3.00 | Unchanged scheduled workloads |
| **Estimated Monthly Total** | **~$130/mo** | **~$13–$16/mo** | **~88–90% savings** |

---

## 2. Frozen AWS Resources, Storage Layout & Naming Conventions

All names below are **frozen** across Terraform, Python, `dbt-athena`, Docker, and IAM policies.

### 2.1 Glue Catalog & Databases

- **Catalog name:** `awsdatacatalog` (default account catalog), region `var.region` (`us-east-1`).
- **4 AWS Glue Databases** (prefixed with `${var.project}_` to avoid collisions in the account-global Glue namespace and enable prefix-scoped IAM ARNs):

| Glue Database | Replaces Postgres Schema | Storage Format | Owner / Writer | MCP Access |
|---|---|---|---|---|
| `aurum_landing` | `public` | External Parquet (Snappy) | `src/ingestion` (`AthenaDataSource`) | **Denied** |
| `aurum_bronze` | `bronze` | Apache Iceberg (Parquet, Snappy) | `dbt-athena` (`br_*` + 3 seeds) | **Denied** |
| `aurum_silver` | `silver` | Apache Iceberg (Parquet, Snappy) | `dbt-athena` (`stg_*`, `int_*`) | Read-only |
| `aurum_gold` | `gold` | Apache Iceberg (Parquet, Snappy) | `dbt-athena` (`mart_*`) | Read-only |

### 2.2 S3 Data Lake Bucket & Prefix Layout

- **Resource:** `aws_s3_bucket.lake`
- **Bucket name:** `${var.project}-lake-${data.aws_caller_identity.current.account_id}` (e.g., `aurum-lake-851459781998`). Kept separate from existing `aws_s3_bucket.artifacts` (`aurum-artifacts-<account_id>`).
- **Security:** Public access block with all four flags `true`; default SSE-S3 (`AES256`); `force_destroy = var.allow_destroy`.
- **Lifecycle rules:**
  - `athena-results/` prefix: expire after **7 days** (`var.lake_athena_results_retention_days = 7`).
  - `athena-unload/` prefix: expire after **1 day** (safety net for crashed `UNLOAD` runs).
  - Bucket-wide: abort incomplete multipart uploads after **7 days**.

Exact S3 prefix tree:

```text
s3://${AURUM_LAKE_BUCKET}/
├── landing/<table>/                            # Raw Snappy Parquet written by src/ingestion/
│   ├── ohlcv_1d/<run_date>_<uuid>.parquet
│   ├── ohlcv_1min/<run_date>_<uuid>.parquet
│   ├── income_stmts_quarterly/<run_date>_<uuid>.parquet
│   ├── income_stmts_yearly/<run_date>_<uuid>.parquet
│   ├── balance_sheet_stmts_quarterly/<run_date>_<uuid>.parquet
│   ├── balance_sheet_stmts_yearly/<run_date>_<uuid>.parquet
│   ├── cashflow_stmts_quarterly/<run_date>_<uuid>.parquet
│   └── cashflow_stmts_yearly/<run_date>_<uuid>.parquet
├── warehouse/<schema>/<table>/<uuid>/          # Managed by dbt-athena (s3_data_naming: schema_table_unique)
│   ├── aurum_bronze/<table>/<uuid>/            # Prefix-isolated for IAM deny on MCP role
│   ├── aurum_silver/<table>/<uuid>/            # Read-only for MCP role
│   └── aurum_gold/<table>/<uuid>/              # Read-only for MCP role
├── athena-results/
│   ├── pipeline/                               # aurum-pipeline workgroup output (7-day expiry)
│   └── mcp/                                    # aurum-mcp-readonly workgroup output (7-day expiry)
└── athena-unload/<uuid>/                       # Transient UNLOAD Parquet for modeling loader (1-day expiry)
```

`s3_data_naming: schema_table_unique` under `s3_data_dir = s3://${AURUM_LAKE_BUCKET}/warehouse/` is load-bearing: it physically isolates `warehouse/aurum_bronze/*`, `warehouse/aurum_silver/*`, and `warehouse/aurum_gold/*` so S3 IAM policies can grant the MCP role read access strictly to gold and silver.

### 2.3 Athena Engine v3 Workgroups

| Workgroup | Terraform Resource | Engine Version | Output Location | Scan Cutoff / Query | Purpose |
|---|---|---|---|---:|---|
| `aurum-pipeline` | `aws_athena_workgroup.pipeline` | `Athena engine version 3` | `s3://${bucket}/athena-results/pipeline/` | 20 GB (`21474836480` bytes, max $0.10/query) | Ingestion watermarks/freshness, `dbt-athena`, `src/modeling`, CLI `infer` |
| `aurum-mcp-readonly` | `aws_athena_workgroup.mcp_readonly` | `Athena engine version 3` | `s3://${bucket}/athena-results/mcp/` | 1 GB (`1073741824` bytes, max $0.005/query) | EC2 MCP server (`run_query`, `catalog`, `get_decisions`, `score_symbols`) |

Both workgroups set:
- `enforce_workgroup_configuration = true`
- `encryption_configuration { encryption_option = "SSE_S3" }`
- `publish_cloudwatch_metrics_enabled = true`
- `force_destroy = var.allow_destroy`

---

## 3. Canonical Environment Variables Contract

| Variable | Default / Value | ECS Tasks | EC2 MCP Host | Local `.env` | Consumer(s) |
|---|---|---|---|---|---|
| `AWS_REGION` | `us-east-1` | Injected | Injected | Optional | All AWS clients, `dbt-athena` |
| `AURUM_LAKE_BUCKET` | `aurum-lake-<acct>` | Injected | Injected | Required | Ingestion, `dbt-athena`, modeling, inference, MCP |
| `AURUM_ATHENA_WORKGROUP` | `aurum-pipeline` | `aurum-pipeline` | `aurum-mcp-readonly` | `aurum-pipeline` | Ingestion, `dbt-athena`, modeling, inference |
| `AURUM_ATHENA_STAGING_DIR` | `s3://${AURUM_LAKE_BUCKET}/athena-results/pipeline/` | `.../pipeline/` | `.../mcp/` | `.../pipeline/` | Ingestion, `dbt-athena`, modeling, inference |
| `AURUM_GLUE_CATALOG` | `awsdatacatalog` | Injected | Injected | Optional | Ingestion, `dbt-athena`, modeling, inference, MCP |
| `AURUM_ATHENA_DB_LANDING` | `aurum_landing` | Injected | Not set | Optional | Ingestion, `dbt-athena` `_sources.yml` |
| `AURUM_ATHENA_DB_BRONZE` | `aurum_bronze` | Injected | Not set | Optional | `dbt-athena` `profiles.yml` |
| `AURUM_ATHENA_DB_SILVER` | `aurum_silver` | Injected | Not set | Optional | `dbt-athena` |
| `AURUM_ATHENA_DB_GOLD` | `aurum_gold` | Injected | Not set | Optional | Modeling, inference, MCP |
| `AURUM_MCP_WORKGROUP` | `aurum-mcp-readonly` | Not set | Injected | Optional (fallback: `AURUM_ATHENA_WORKGROUP`) | `src/mcp/db.py` |
| `AURUM_MCP_STAGING_DIR` | Fallback: `AURUM_ATHENA_STAGING_DIR`, then `s3://${AURUM_LAKE_BUCKET}/athena-results/mcp/` | Not set | Injected | Optional | `src/mcp/db.py` |
| `AURUM_MCP_SCHEMAS` | `aurum_gold` (Python) / `aurum_gold,aurum_silver` (Terraform) | Not set | `aurum_gold,aurum_silver` | Optional | `src/mcp/db.py`, `src/mcp/catalog.py` |
| `AURUM_MCP_TIMEOUT_MS` | `30000` (30.0s, calls `stop_query_execution` on timeout) | Not set | `30000` | Optional | `src/mcp/db.py` |
| `AURUM_MCP_MAX_ROWS` | `1000` | Not set | `1000` | Optional | `src/mcp/db.py` |

**Retained unchanged:** `AURUM_ARTIFACTS_BUCKET`, `AURUM_GIT_SHA`, `AURUM_NUM_THREADS`, `SEC_USER_AGENT`.  
**Retired RDS-only variables** (injected only when `var.rds_enabled = true`): `HOST`, `PORT`, `AURUM_USERNAME`, `AURUM_PASSWORD`, `AURUM_MCP_USERNAME`, `AURUM_MCP_PASSWORD`, `DB_NAME`.

---

## 4. Python Dependencies & Wheel Compatibility (`pyproject.toml` + `uv.lock`)

CI runs:

```bash
uv sync --locked --no-build --group modeling --group mcp --group paper --group backtesting
```

Every runtime and test dependency must therefore ship prebuilt wheels.

| Section | Action | Package | Rationale |
|---|---|---|---|
| `[project].dependencies` | **Promote** from `modeling` | `"boto3>=1.43.89"` | Needed by `src/ingestion` and `src/utils/athena.py`; already locked with wheels |
| `[project].dependencies` | **Promote** from `modeling` | `"pyarrow>=25.0.0"` | Needed by `src/ingestion` Parquet writer and `src/modeling` `UNLOAD` reader; already locked with wheels |
| `[project].dependencies` | **Keep** | `"sqlalchemy==2.0.52"` | Still used by `src/paper/ledger.py` (SQLite) and legacy `PostgresDataSource` |
| `[project].dependencies` | **Keep temporarily** | `"psycopg2-binary>=2.9.12"` | Retained during cutover for `PostgresDataSource` and legacy tests; remove in a follow-up cleanup PR after RDS is deleted |
| `[dependency-groups].dbt` | **Replace** `dbt-postgres>=1.11.0` | `"dbt-athena>=1.9.0"` (locked `1.11.3`) | Official dbt Labs adapter (not legacy `dbt-athena-community`). Stays isolated in `dbt` group because `dbt-core` pulls sdist-only `dbt-core-experimental-parser` |
| `[dependency-groups].modeling` | **Remove** | `"boto3>=1.43.89"`, `"pyarrow>=25.0.0"` | Promoted to `[project].dependencies` |
| `[dependency-groups].modeling` | **Remove** | `"asyncpg>=0.32.0"`, `"greenlet>=3.5.3"` | No longer needed once `src/inference/run.py` and `src/mcp/db.py` move to `boto3` Athena client |
| `[dependency-groups].modeling` | **Keep** | `"aiobotocore[boto3]>=3.9.2"`, `"lightgbm>=4.7.0"`, `"matplotlib>=3.11.1"`, `"scikit-learn>=1.5"`, `"scipy>=1.18.1"` | `aiobotocore` still used by `src/inference/resolve.py` for concurrent S3 model fetches |
| `dev`, `mcp`, `paper`, `backtesting` | **Unchanged** | — | No Athena-specific additions needed |

**Explicit non-dependencies:** Do **not** add `pyathena` or `awswrangler`. Pure `boto3` + `pyarrow`:
- Avoids `pyathena`'s pandas pin conflicts with `pandas==3.0.5`.
- Keeps CI `--no-build` 100% risk-free.
- Gives direct control over `stop_query_execution` on timeout and `UNLOAD` S3 prefix cleanup.
- Matches `dbt-athena>=1.11`, which also executes directly via `boto3` Athena APIs.

---

## 5. Subsystem 1 — Ingestion (`src/ingestion/`)

### 5.1 Landing Table Format

Landing tables are **unpartitioned Hive External Parquet (Snappy)** tables registered in Glue database `aurum_landing` at `s3://${AURUM_LAKE_BUCKET}/landing/<table>/`.

Why External Parquet (not Iceberg) at landing:
- Zero PyIceberg/Spark/JVM runtime dependencies in the ingestion container.
- No `MSCK REPAIR TABLE` needed: unpartitioned prefixes expose every newly uploaded Parquet file to Athena immediately on `PutObject`.
- Chunked writes from `OHLCVDataSource` keep peak memory bounded to one symbol batch.
- `truncate` is an instantaneous S3 prefix delete (no full-table DELETE rewrite).
- Total landing footprint is ~270 MB Snappy Parquet (~$0.0004 per full scan). Bronze, silver, and gold are all Apache Iceberg.

### 5.2 Column Normalization Rule (Sink Boundary Only)

Owned strictly inside `AthenaDataSource` (`src/ingestion/datasources/storage/athena.py`), **not** inside `Feed.process()`:

```python
def normalize_column_name(name: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", name.strip().lower()).strip("_")
```

Concrete mappings:

| Feed / Metadata Column | Normalized Athena / Glue Column |
|---|---|
| `"ADJ CLOSE"` | `adj_close` |
| `"STOCK SPLITS"` | `stock_splits` |
| `"RUN_DATE"` | `run_date` |
| `"EXECUTION_ID"` | `execution_id` |
| `"MD5_HASH"` | `md5_hash` |
| `"SYMBOL"` | `symbol` |
| `"DATE"` | `date` |
| `"QTR"` / `"FY"` | `qtr` / `fy` |

**Why normalize at the sink boundary:** `BaseFeed._add_write_metadata` continues hashing uppercase `cols_for_pk` (`SYMBOL=AAPL||DATE=2026-01-02`), preserving **bit-for-bit identical `md5_hash` values** and leaving `BaseFeed`, both `Feed` subclasses, and existing datasource unit tests unchanged. `AthenaDataSource` normalizes:
- DataFrame column names in `write_data` (raising `ValueError` on duplicate normalized names).
- `group_by` and `date_column` in `get_watermarks`.
- `column` in `get_max_value`.

### 5.3 PyArrow → Glue Parquet Safety Rules

1. Cast every `timestamp` column (including timezone-aware) to UTC timezone-naive **`pa.timestamp("us")`** — Athena/Trino rejects nanosecond Parquet timestamps (`timestamp[ns]`) with `HIVE_BAD_DATA`.
2. Cast `large_string`, `object`, and all-null (`pa.null()`) columns to **`pa.string()`** — Glue rejects `null` types and Hive readers dislike `large_string`.
3. Map PyArrow types to Glue DDL types:
   - `int64` / `int32` → `bigint`
   - `float64` / `float32` → `double`
   - `bool` → `boolean`
   - `date32` → `date`
   - `timestamp[us]` → `timestamp`
   - `string` → `string`
4. Register Glue `EXTERNAL_TABLE` on first write when `glue.get_table` raises `EntityNotFoundException`, using:
   - `SerdeInfo.SerializationLibrary`: `org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe`
   - `InputFormat`: `org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat`
   - `OutputFormat`: `org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat`
   - `Parameters`: `{"classification": "parquet", "EXTERNAL": "TRUE"}`
   - `Location`: `s3://{bucket}/{s3_prefix}/{table}/`
5. Evolve schema additively via `glue.update_table` when a later write introduces columns absent from the existing Glue table definition (append new columns to preserve Parquet schema compatibility).

### 5.4 `AthenaDataSource` Contract (`src/ingestion/datasources/storage/athena.py`)

Self-contained (uses `boto3` + `pyarrow` directly, zero import from `src/utils/athena.py` so Worker 1 builds and tests independently), registered via `@register_datasource("athena")`:

- `write_data(run_date: str, data: pd.DataFrame) -> None`: empty-frame no-op; normalize columns (reject collisions); coerce Arrow table per §5.3; write Snappy Parquet bytes via `s3.put_object` to `{s3_prefix}/{table}/{run_date}_{uuid4().hex}.parquet`; ensure Glue table exists (cached per instance).
- `get_watermarks(group_by: str = "symbol", date_column: str = "date") -> dict[str, date]`: normalize + `validate_identifier`; if Glue table does not exist return `{}`; run Athena `SELECT "{group_by}" AS group_key, MAX("{date_column}") AS max_date FROM "{database}"."{table}" GROUP BY "{group_by}"`; parse values via `pd.Timestamp(...).date()`.
- `get_max_value(column: str)`: normalize + `validate_identifier`; if Glue table does not exist return `None`; run Athena `SELECT MAX("{column}") AS max_value FROM "{database}"."{table}"`; return `None` when empty or NULL.
- `truncate() -> str`: validate `database` and `table`; paginate `s3.list_objects_v2(Prefix=f"{s3_prefix}/{table}/")` and batch `s3.delete_objects` in chunks of 1000; leave Glue table metadata intact (no-op if empty or missing); return `f"{database}.{table}"`.
- `connect()` / `disconnect()`: lazy boto3 client construction / no-op cleanup to satisfy `freshness.py`.

### 5.5 Wiring Changes

- `src/ingestion/runner.py`: add `from src.ingestion.datasources.storage import athena` so `@register_datasource("athena")` fires on import.
- `src/ingestion/truncate.py`: run `check_freshness()` first (unchanged), then dispatch:
  - `output.get("type") == "athena"` → `AthenaDataSource(output).truncate()`
  - `output.get("type") == "postgres"` → existing Postgres `TRUNCATE TABLE` path (kept during cutover)
  - Anything else → `raise ValueError(...)`
- **All 8 YAML configs** (`src/ingestion/configs/yahoo/{ohlcv_1d,ohlcv_1min}.yaml` and `src/ingestion/configs/edgar/{balance_sheet,cashflow,income}_statements_{quarterly,yearly}.yaml`) switch `output_datasource` to:

```yaml
output_datasource:
  type: "athena"
  name: "<feed_name>_sink"
  region_env: "AWS_REGION"
  bucket_env: "AURUM_LAKE_BUCKET"
  staging_dir_env: "AURUM_ATHENA_STAGING_DIR"
  workgroup_env: "AURUM_ATHENA_WORKGROUP"
  catalog_env: "AURUM_GLUE_CATALOG"
  database_env: "AURUM_ATHENA_DB_LANDING"
  database: "aurum_landing"
  s3_prefix: "landing"
  table: "<table>"
  primary_key: "MD5_HASH"
  cols_for_pk:
    - "SYMBOL"
    - "<DATE | QTR | FY>"
    # EDGAR configs also include "CONCEPT"
```

---

## 6. Subsystem 2 — `dbt-athena` Medallion (`src/transformation/aurum_dwh/`)

### 6.1 `docker/dbt/profiles.yml`

```yaml
aurum_dwh:
  target: default
  outputs:
    default:
      type: athena
      s3_staging_dir: "{{ env_var('AURUM_ATHENA_STAGING_DIR') }}"
      s3_data_dir: "s3://{{ env_var('AURUM_LAKE_BUCKET') }}/warehouse/"
      s3_data_naming: schema_table_unique
      region_name: "{{ env_var('AWS_REGION', 'us-east-1') }}"
      database: "{{ env_var('AURUM_GLUE_CATALOG', 'awsdatacatalog') }}"
      schema: "{{ env_var('AURUM_ATHENA_DB_BRONZE', 'aurum_bronze') }}"
      work_group: "{{ env_var('AURUM_ATHENA_WORKGROUP', 'aurum-pipeline') }}"
      threads: 4
      num_retries: 3
      poll_interval: 1.0
```

### 6.2 `src/transformation/aurum_dwh/dbt_project.yml`

Model defaults:

```yaml
models:
  aurum_dwh:
    +table_type: iceberg
    +format: parquet
    +write_compression: snappy
    +s3_data_naming: schema_table_unique
    bronze:
      +schema: aurum_bronze
      +materialized: incremental
      +incremental_strategy: merge
    silver:
      +schema: aurum_silver
      +materialized: incremental
      +incremental_strategy: merge
    gold:
      +schema: aurum_gold
      +materialized: table
```

Seed configuration (column types verified verbatim against `seeds/*.csv`):

```yaml
seeds:
  aurum_dwh:
    +schema: aurum_bronze
    +s3_data_naming: schema_table_unique
    +seed_by_insert: false
    company_meta:
      +column_types:
        symbol: varchar
        company_name: varchar
        sector: varchar
        industry: varchar
        headquarter_locations: varchar
        date_added: varchar
        cik: bigint
        founded: varchar
    concept_map:
      +column_types:
        concept: varchar
        canonical_name: varchar
        statement: varchar
        sign: integer
        priority: integer
    selected_features:
      +column_types:
        feature_name: varchar
        rank: integer
        mean_abs_shap: double
        selected: boolean
        model_version: varchar
```

`macros/generate_schema_name.sql` remains unchanged: it returns `custom_schema_name | trim` verbatim, routing models to `aurum_bronze`, `aurum_silver`, and `aurum_gold`.

### 6.3 Iceberg Partitioning Plan (20 Models)

> [!CAUTION]
> **Athena 100-Partition CTAS Limit (`HIVE_TOO_MANY_OPEN_PARTITIONS`):** Never partition 26-year daily tables by `month(date)` (321 partitions > 100 limit causes CTAS failure). Use **`year(date)`** (27 partitions across 2000–2026), which stays safely under the 100-partition ceiling while still pruning ~96% of scanned data for single-day inference and MCP queries.

| Partitioning | Models |
|---|---|
| `partitioned_by=['year(date)']` | `br_ohlcv_1d`, `stg_ohlcv_daily`, `int_technicals_daily`, `int_features_daily`, `mart_features`, `mart_training_set`, `mart_feature_summary` |
| `partitioned_by=['month(datetime)']` | `br_ohlcv_1min` |
| Unpartitioned | `br_income_stmts_quarterly`, `br_income_stmts_yearly`, `br_cashflow_stmts_quarterly`, `br_cashflow_stmts_yearly`, `br_balance_sheet_stmts_quarterly`, `br_balance_sheet_stmts_yearly`, `stg_financials_long`, `stg_companies`, `int_market_daily`, `int_fundamentals_wide`, `int_fundamental_ratios`, `mart_stock_screener` |

### 6.4 Numeric Typing Standard

Cast every continuous numeric, price, ratio, and financial value in Bronze to **`DOUBLE`** (`cast(x as double)`). **Never** use bare `DECIMAL` — in Trino, `CAST(x AS DECIMAL)` defaults to `DECIMAL(38, 0)` and silently truncates fractional digits to integers, while wide `DECIMAL(p, s)` triggers `Decimal overflow` in chained financial ratios and complicates float32 Arrow reads. Use explicit `DOUBLE` literals (`0e0`, `1e0`, `2e0`, `10e0`, `50e0`, `100e0`, `0.21e0`, `0.60e0`) in arithmetic/window expressions so Trino never mixes `DOUBLE` and `DECIMAL`.

### 6.5 Complete Postgres → Athena / Trino SQL Rewrite Map

Every construct across the 20 models, `_sources.yml`, 4 `_*_models.yml` files, and 7 singular tests:

| # | Postgres Construct | Where Used | Athena / Trino Replacement |
|---|---|---|---|
| 1 | `incremental_strategy='delete+insert'` | 13 incremental models | `table_type='iceberg'`, `incremental_strategy='merge'` (source batches are deduplicated on `unique_key` before merge to prevent `AMBIGUOUS_ROW`) |
| 2 | `indexes=[{'columns': ['date', 'symbol']}]` | `mart_features.sql` | Remove `indexes`; add `partitioned_by=['year(date)']` |
| 3 | Uppercase quoted landing columns (`"SYMBOL"`, `"ADJ CLOSE"`, `"STOCK SPLITS"`, ...) | 8 `br_*.sql`, `_sources.yml` | Unquoted lowercase snake_case (`symbol`, `adj_close`, `stock_splits`, `run_date`, `execution_id`, `md5_hash`, ...) |
| 4 | `_sources.yml` `schema: public`, `database: aurum`, `loaded_at_field: "\"RUN_DATE\"::timestamp"` | `models/bronze/_sources.yml` | `schema: "{{ env_var('AURUM_ATHENA_DB_LANDING', 'aurum_landing') }}"`, `database: "{{ env_var('AURUM_GLUE_CATALOG', 'awsdatacatalog') }}"`, `loaded_at_field: "cast(cast(run_date as date) as timestamp)"` (Trino rejects direct `cast('2026-01-01' as timestamp)` without `HH:MM:SS`) |
| 5 | `::type` casts | All 20 models, `_bronze_models.yml`, `_staging_models.yml`, `assert_long_window_features_populated.sql` | `cast(x as date \| timestamp \| double \| bigint \| integer \| boolean \| varchar)` (`null::text` → `cast(null as varchar)`) |
| 6 | `coalesce(max(col), '1900-01-01'::date) - interval '{{ var(...) }} days'` | All incremental lookback / warm-up filters | `date_add('day', -{{ var(...) }}, coalesce(max(col), date '1900-01-01'))` |
| 7 | `fiscal_period_end + interval '{{ var("fundamental_lag_days_...") }} days'` | `int_fundamentals_wide.sql` | `date_add('day', {{ var("fundamental_lag_days_quarterly") }}, fiscal_period_end)` / `date_add('day', {{ var("fundamental_lag_days_annual") }}, fiscal_period_end)` |
| 8 | `date - date` | `int_fundamentals_wide.sql`, `int_fundamental_ratios.sql`, `int_features_daily.sql` | `date_diff('day', earlier_date, later_date)` (**arg order:** `date_diff('day', d1, d2) = d2 - d1`) |
| 9 | `(select max(date) from ...) - 60` | `tests/assert_long_window_features_populated.sql` | `date_add('day', -60, (select max(date) from {{ ref('int_market_daily') }}))` |
| 10 | YAML date bounds (`'1990-01-01'::date`, `current_date + 1`, `current_date + interval '2 years'`) | `_bronze_models.yml`, `_staging_models.yml` | `date '1990-01-01'`, `timestamp '1990-01-01 00:00:00'`, `date_add('day', 1, current_date)`, `cast(date_add('day', 1, current_date) as timestamp)` (for `br_ohlcv_1min.datetime`), `date_add('year', 2, current_date)` |
| 11 | `make_date(fiscal_year, fiscal_quarter * 3, 1)` & `make_date(fiscal_year, 12, 31)` | `stg_financials_long.sql` | `date_add('day', -1, date_add('month', 1, from_iso8601_date(format('%04d-%02d-01', fiscal_year, fiscal_quarter * 3))))` and `from_iso8601_date(format('%04d-12-31', fiscal_year))` |
| 12 | `substring(x from 'regex')::int` | `stg_financials_long.sql`, `stg_companies.sql` | `try_cast(nullif(regexp_extract(x, 'regex', 1), '') as integer)` |
| 13 | `btrim(x)` | `stg_companies.sql` | `trim(x)` |
| 14 | `select distinct on (...)` | `int_features_daily.sql`, `mart_stock_screener.sql` | `row_number() over (partition by ... order by ...) as _rn` filtered with `where _rn = 1` (project explicit columns or exclude `_rn` downstream) |
| 15 | `regr_count(log_ret, market_log_ret) over w_252 >= 200` | `int_technicals_daily.sql` | `count(case when log_ret is not null and market_log_ret is not null then 1 end) over w_252 >= 200` (`regr_slope`, `corr`, and `WINDOW w AS (...)` are native in Athena Engine v3 / Trino) |
| 16 | `greatest()` / `least()` NULL semantics | `int_technicals_daily.sql`, `int_fundamental_ratios.sql`, `mart_features.sql` | See §6.6 audit below — Postgres ignores NULLs, Trino propagates NULLs |
| 17 | `percentile_cont(array[0.01, 0.99])` & `percentile_cont(0.5)` | `mart_features.sql` | `approx_percentile(cast({{ feature }} as double), array[0.01, 0.99])` (1-indexed `[1]`/`[2]` matches Postgres; NULL array subscripts safely to NULL) and `approx_percentile(cast({{ feature }} as double), 0.5)` |
| 18 | `extract(isodow from date)::int`, `extract(month from date)::int`, `(date = max(date) over ...)::int` | `mart_features.sql` | `cast(day_of_week(date) as integer)`, `cast(month(date) as integer)`, `case when date = max(date) over (...) then 1 else 0 end` |
| 19 | `lower(selected::text)` | `mart_feature_summary.sql` | `lower(cast(selected as varchar))` |
| 20 | `column_name like 'fwd\_ret%'` | `tests/assert_no_targets_in_feature_summary.sql` | `column_name like 'fwd\_ret%' escape '\'` |

### 6.6 `greatest()` / `least()` NULL-Propagation Audit

Postgres ignores NULL arguments in `greatest()`/`least()`; Trino returns NULL if **any** argument is NULL.

| Expression / Model | Behavior Under Trino | Required Action |
|---|---|---|
| `true_range` (`int_technicals_daily.sql`) | Would become NULL on bar 1 when `lag(adj_close)` is NULL | Wrap both `lag` terms in `coalesce(..., adj_high - adj_low)` so bar 1 stays `adj_high - adj_low` |
| `parkinson_vol_21d`, `downside_dev_21d` (`int_technicals_daily.sql`) | Sliding-window `avg(...)` subtraction can drift to `-1e-16` in IEEE 754 float64, causing `sqrt()` to return `NaN` | Clamp `avg(...)` with `greatest(..., 0e0)` before `sqrt()` (PR #109) |
| `downside_dev_21d`, `avg_gain_14`, `avg_loss_14` (`int_technicals_daily.sql`) | Returns NULL on bar 1 so `avg()` skips the undefined return | Keep raw `greatest`/`least` — mathematically cleaner than synthesizing `0` |
| `idio_vol_252d` (`int_technicals_daily.sql`) | Returns NULL when `market_corr_252d` is NULL (<200 bars) | Keep raw `greatest` — fixes Postgres returning `0` on insufficient history |
| `roic` (`int_fundamental_ratios.sql`) | `greatest(NULL, 0e0)` becomes NULL, so `coalesce(..., 0.21e0)` activates | Write `coalesce(least(greatest(w.tax_expense_ttm / nullif(w.pretax_income_ttm, 0), 0e0), 0.60e0), 0.21e0)` — fixes a latent Postgres bug where the 21% fallback was unreachable |
| `stoch_k_14` (`int_technicals_daily.sql`) & winsorization (`mart_features.sql`) | Already guarded with `case when ... is null then null` | No change needed beyond `double` literals |

### 6.7 Iceberg Table Maintenance

Schedule or run quarterly via `aurum-pipeline` workgroup to compact small files and expire old snapshots on incremental Iceberg tables:

```sql
OPTIMIZE aurum_silver.int_technicals_daily REWRITE DATA USING BIN_PACK;
VACUUM aurum_silver.int_technicals_daily;
```

---

## 7. Subsystem 3 — Shared Athena Client, Modeling, Inference & MCP

### 7.1 Shared Client (`src/utils/athena.py`)

Exact public API contract:

- `AthenaSettings` (dataclass/model): `region`, `workgroup`, `staging_dir`, `catalog`, `lake_bucket: str | None = None`, `timeout_s: float = 300.0`, `poll_interval_s: float = 0.5`. Helper `AthenaSettings.from_env(...)`.
- `AthenaQueryError(RuntimeError)`: raised on `FAILED` / `CANCELLED` / timeout, carrying Athena `StateChangeReason` and `QueryExecutionId`.
- `validate_identifier(identifier: str) -> str`: rejects anything not matching `^[A-Za-z_][A-Za-z0-9_]*$`.
- `AthenaClient`:
  - `execute_query(sql: str, database: str | None = None, timeout_s: float | None = None) -> str`: calls `start_query_execution`, polls `get_query_execution`, calls `stop_query_execution` on timeout and raises `AthenaQueryError`.
  - `fetch_results(query_execution_id: str, max_rows: int = 1000) -> dict[str, Any]`: paginates `get_query_results`, skips header row on page 1, converts values using `ResultSetMetadata.ColumnInfo` (`Type`: `integer`/`bigint`/`smallint`/`tinyint` → `int`, `double`/`float`/`real`/`decimal` → `float`, `boolean` → `bool`, `date`/`timestamp`/`varchar`/other → `str`; NULL when `VarCharValue` missing), fetches up to `max_rows + 1` to report exact `truncated: bool`.
  - `query_rows(sql: str, database: str | None = None, max_rows: int = 1000, timeout_s: float | None = None) -> dict[str, Any]`: combines `execute_query` + `fetch_results` and returns `{"columns", "rows", "row_count", "truncated", "elapsed_ms", "query_execution_id"}`.
  - `read_declared_types(schema: str, table: str) -> dict[str, str]`: queries `information_schema.columns` (ordered by `ordinal_position`) and returns `{column_name: data_type}` or raises `ValueError` if missing.
  - `unload_to_parquet(sql: str, schema: pa.Schema, path: Path, database: str | None = None) -> int`: runs `UNLOAD ({sql}) TO 's3://{lake_bucket}/athena-unload/{uuid}/' WITH (format = 'PARQUET', compression = 'SNAPPY')`, streams each output object through `pyarrow.parquet` into a `pq.ParquetWriter` writing `partial = path.with_suffix(f"{path.suffix}.{uuid}.partial")`, casts chunks to `schema`, atomically replaces `path` (raising `ValueError` if 0 rows), and deletes all objects under `athena-unload/{uuid}/` in `finally:`.

### 7.2 Modeling (`src/modeling/config.py`, `src/modeling/data/loader.py`, `src/modeling/configs/*.yaml`)

- **`SourceConfig`** replaces Postgres credentials with:
  - `db_schema: str = "aurum_gold"`
  - `table: str = "mart_training_set"`
  - `predict_table: str = "mart_features"`
  - `region_env: str = "AWS_REGION"`
  - `workgroup_env: str = "AURUM_ATHENA_WORKGROUP"`
  - `staging_dir_env: str = "AURUM_ATHENA_STAGING_DIR"`
  - `lake_bucket_env: str = "AURUM_LAKE_BUCKET"`
  - `catalog_env: str = "AURUM_GLUE_CATALOG"`
- **`ATHENA_PULL_TYPES`** (prefix-matched on lowercase `information_schema.columns.data_type` to handle `decimal(p, s)`, `varchar(n)`, `timestamp(p)`):
  - `double`, `real`, `float`, `decimal`, `tinyint`, `smallint`, `integer`, `int`, `bigint` → SQL `cast("col" as double)`, Arrow `pa.float32()`
  - `date` → SQL `cast("col" as timestamp)`, Arrow `pa.timestamp("us")`
  - `timestamp` → SQL `cast("col" as timestamp)`, Arrow `pa.timestamp("us")`
  - `varchar`, `char`, `string` → SQL `"col"`, Arrow `pa.string()`
  - `boolean` → SQL `"col"`, Arrow `pa.bool_()`
- **`load_training_frame(config, columns=None)`**:
  1. Queries `SELECT MAX("date") AS max_date FROM "{schema}"."{table}"`.
  2. Checks `config.cache.dir / f"{table}_{max_date}.parquet"` — returns `pd.read_parquet(..., columns=columns)` on hit.
  3. On miss, reads `declared_types`, builds `(query, arrow_schema)` via `build_panel_query()`, downloads via `client.unload_to_parquet()`, and reads back with `columns=columns`.

### 7.3 Inference (`src/inference/run.py`)

- Replaces `AsyncEngine`/`asyncpg` with `AthenaClient` run inside `asyncio.to_thread()` inside `asyncio.gather(_prepare(config, version), load_day(client, config, asof))` so S3 model fetch and Athena query still overlap.
- `load_day()` reads a single date (~503 rows) via `client.query_rows()` (no `UNLOAD` — stays compatible with the read-only `aurum-mcp-readonly` workgroup) and casts columns via `_typed()` using the exact `pa.Schema` from `build_panel_query()`.
- Updates `arun_decide()` to build `AthenaClient` from `config.source` and remove `engine.dispose()`.

### 7.4 MCP Server (`src/mcp/db.py`, `src/mcp/catalog.py`, `src/mcp/server.py`)

- `src/mcp/db.py`:
  - Replaces `get_engine()` / `get_async_engine()` with `@lru_cache(maxsize=1) def get_client() -> AthenaClient` configured from `AURUM_MCP_WORKGROUP` (default `aurum-mcp-readonly`, fallback `AURUM_ATHENA_WORKGROUP`) and `AURUM_MCP_STAGING_DIR` (fallback `AURUM_ATHENA_STAGING_DIR`, then `s3://${AURUM_LAKE_BUCKET}/athena-results/mcp/`).
  - `allowed_schemas()` defaults to `aurum_gold`.
  - `ALLOWED_FIRST_WORDS = ("select", "with", "explain", "show", "describe")`.
  - `WRITE_WORDS` expands with Athena/Iceberg mutation and exfiltration verbs: **`unload`**, **`msck`**, **`optimize`**, **`prepare`**, **`execute`**, **`deallocate`**, **`use`** (in addition to existing `insert`, `update`, `delete`, `merge`, `drop`, `create`, `alter`, `truncate`, `grant`, `revoke`, `copy`, `into`, `call`, `do`, `lock`, `vacuum`, `reindex`, `cluster`, `refresh`, `comment`, `set`, `reset`).
  - `run_select(sql, max_rows=None)` runs `check_select(sql)` then `get_client().query_rows(...)` with timeout `AURUM_MCP_TIMEOUT_MS / 1000.0`.
- `src/mcp/catalog.py`:
  - Replaces Postgres `ANY(:schemas)` with validated Trino SQL:
    `SELECT table_schema, table_name, column_name, data_type FROM information_schema.columns WHERE table_schema IN (...) [AND table_name = '...'] ORDER BY table_schema, table_name, ordinal_position`
- `src/mcp/server.py`:
  - Default `schema: str = "aurum_gold"` on `list_tables` and `describe_table`.
  - `_decisions()` calls `run.decide_day(db.get_client(), config, version or "latest-narrow", asof)`.

---

## 8. Subsystem 4 — Terraform, IAM, Docker & CI/CD

### 8.1 New File: `infra/terraform/athena.tf`

Creates:
- `aws_s3_bucket.lake` (`${var.project}-lake-${account_id}`, `force_destroy = var.allow_destroy`)
- `aws_s3_bucket_public_access_block.lake` (all four flags `true`)
- `aws_s3_bucket_server_side_encryption_configuration.lake` (`AES256`)
- `aws_s3_bucket_lifecycle_configuration.lake` (`athena-results/` 7d, `athena-unload/` 1d, abort multipart 7d)
- `aws_glue_catalog_database.landing` (`aurum_landing`), `.bronze` (`aurum_bronze`), `.silver` (`aurum_silver`), `.gold` (`aurum_gold`)
- `aws_athena_workgroup.pipeline` (`aurum-pipeline`, Engine v3, 20 GB cutoff)
- `aws_athena_workgroup.mcp_readonly` (`aurum-mcp-readonly`, Engine v3, 1 GB cutoff)

### 8.2 Least-Privilege IAM Matrix

| Service / Action Scope | `aurum-ecs-task` (Pipeline) | `aurum-mcp` (EC2 Read-Only) |
|---|---|---|
| Athena queries (`Start/Stop/GetQueryExecution`, `GetQueryResults`, `GetWorkGroup`) | `workgroup/aurum-pipeline` | `workgroup/aurum-mcp-readonly` **only** |
| Glue catalog reads (`GetDatabase(s)`, `GetTable(s)`, `GetPartition(s)`) | `catalog`, `aurum_landing`, `aurum_bronze`, `aurum_silver`, `aurum_gold` | `catalog`, `aurum_gold`, `aurum_silver` **only** |
| Glue catalog writes (`Create/Update/DeleteTable`, `BatchCreate/DeletePartition`, `Create/UpdateDatabase`) | `catalog`, all 4 `aurum_*` databases | **Denied** |
| S3 `lake` bucket (`ListBucket`, `GetBucketLocation`) | Entire `lake` bucket | Scoped by `s3:prefix` to `warehouse/aurum_gold/*`, `warehouse/aurum_silver/*`, `athena-results/mcp/*` |
| S3 `lake` object reads (`GetObject`) | `lake/*` | `warehouse/aurum_gold/*`, `warehouse/aurum_silver/*`, `athena-results/mcp/*` **only** |
| S3 `lake` object writes/deletes (`PutObject`, `DeleteObject`, `AbortMultipartUpload`) | `lake/*` | `athena-results/mcp/*` **only** (NO write/delete on `warehouse/*` or `landing/*`) |
| Existing EFS / SNS / `artifacts` bucket | EFS mount+write, `sns:Publish`, `s3:PutObject` on `artifacts/*` | SSM Core, ECR pull, `s3:ListBucket` + `s3:GetObject` on `artifacts/runs/*` |

### 8.3 RDS Decommissioning Toggle (`rds_enabled = false`)

- Add `variable "rds_enabled" { type = bool; default = false }` in `infra/terraform/variables.tf`.
- Gate with `count = var.rds_enabled ? 1 : 0`:
  - `rds.tf`: `aws_db_subnet_group.aurum`, `aws_db_parameter_group.aurum`, `aws_db_instance.aurum`.
  - `main.tf`: `aws_ssm_parameter.db_username`, `aws_ssm_parameter.db_password`, port 5432 ingress blocks on `aws_security_group.data` (keep NFS port 2049 for EFS).
  - `mcp_host.tf`: `aws_ssm_parameter.mcp_username`, `aws_ssm_parameter.mcp_password`, and matching `ReadMcpCredentials` IAM statement.
  - `tasks.tf` / `mcp_host.tftpl`: always inject Athena env vars (§3); only inject `HOST`/`PORT`/`AURUM_USERNAME`/`AURUM_PASSWORD` (and `AURUM_MCP_USERNAME`/`AURUM_MCP_PASSWORD` on MCP) when `var.rds_enabled` is `true`.
- Default updates in `infra/terraform/variables.tf`:
  - `db_password` default `""`
  - `mcp_password` default `""`
  - `monthly_budget_usd` default `25`
  - `mcp_schemas` default `"aurum_gold,aurum_silver"`
  - Add `lake_athena_results_retention_days` default `7`
- New outputs in `infra/terraform/outputs.tf`: `lake_bucket`, `athena_workgroup_pipeline`, `athena_workgroup_mcp_readonly`, `glue_databases`; change `rds_endpoint` to `one(aws_db_instance.aurum[*].address)`.
- `scripts/deploy.sh`:
  - `check_secrets` requires `TF_VAR_sec_user_agent` and `TF_VAR_alert_email`; only requires `TF_VAR_db_password` / `TF_VAR_mcp_password` when `${TF_VAR_rds_enabled:-false}` is `"true"`.
  - `cmd_destroy` applies `force_destroy` targets for `aws_s3_bucket.lake`, `aws_athena_workgroup.pipeline`, `aws_athena_workgroup.mcp_readonly`, `aws_ecr_repository.aurum`, `aws_s3_bucket.artifacts`, and targets `aws_db_instance.aurum[0]` only when present in Terraform state.
- `.github/workflows/terraform.yml` & `terraform-destroy.yml`: keep passing optional `TF_VAR_db_password`/`TF_VAR_mcp_password` (empty secrets are fine when `rds_enabled = false`; `TF_VAR_rds_enabled` defaults to `false`).
- `docker/aurum.Dockerfile`: update comments (Athena env vars replace Postgres env vars); slim `mcp` stage already copies `src/utils/` so it picks up `src/utils/athena.py` automatically; default stage installs `dbt-athena` via `--group dbt`.
- `docker-compose.modeling.yml`: remove `HOST: host.docker.internal` and `extra_hosts`; mount `~/.aws:/home/aurum/.aws:ro`; pass `AWS_REGION` and `AWS_PROFILE` alongside `env_file: .env`.

---

## 9. Parallel Implementation Plan (4 Disjoint `gemini-helium` Workers)

File ownership is strictly disjoint (pairwise intersection = ∅). Workers 1 and 3 do not depend on each other's files (`AthenaDataSource` uses `boto3`+`pyarrow` directly; `boto3` and `pyarrow` are already installed via the `modeling` group), so all four workers can run concurrently.

| Worker | Subsystem | Owned Files (Exclusive) | Local Verification (No Live Data) |
|---|---|---|---|
| **Worker 1** | Ingestion Athena Sink | `src/ingestion/datasources/storage/athena.py` (new), `src/ingestion/runner.py`, `src/ingestion/truncate.py`, `src/ingestion/configs/yahoo/*.yaml` (2), `src/ingestion/configs/edgar/*.yaml` (6), `tests/ingestion/test_athena_datasource.py` (new), `tests/ingestion/test_truncate.py`, `tests/ingestion/test_freshness.py` (if needed) | `uv run ruff check src/ingestion/` && `uv run pytest tests/ingestion/ -v` |
| **Worker 2** | `dbt-athena` Medallion | `docker/dbt/profiles.yml`, `src/transformation/aurum_dwh/dbt_project.yml`, `src/transformation/aurum_dwh/models/bronze/_sources.yml`, all 20 model `.sql` files, all 4 `_*_models.yml` files, all 7 `tests/*.sql` singular tests | `DBT_PROFILES_DIR=$PWD/docker/dbt AURUM_LAKE_BUCKET=test AURUM_ATHENA_STAGING_DIR=s3://test/athena-results/pipeline/ uv run --group dbt dbt parse --project-dir src/transformation/aurum_dwh` |
| **Worker 3** | Athena Client, Modeling, Inference & MCP | `src/utils/athena.py` (new), `src/modeling/config.py`, `src/modeling/data/loader.py`, `src/modeling/configs/*.yaml` (2), `src/inference/run.py`, `src/mcp/db.py`, `src/mcp/catalog.py`, `src/mcp/server.py`, `tests/utils/test_athena.py` (new), `tests/modeling/{conftest,test_config,test_loader,test_loader_pull,test_registry}.py`, `tests/inference/test_inference.py`, `tests/mcp/{test_db,test_catalog,test_server}.py` | `uv run ruff check src/utils/ src/modeling/ src/inference/ src/mcp/` && `uv run pytest tests/utils/ tests/modeling/ tests/inference/ tests/mcp/ -v` |
| **Worker 4** | Terraform, IAM, Deps, Docker & CI/CD | `pyproject.toml`, `uv.lock`, `infra/terraform/athena.tf` (new), `infra/terraform/{main,rds,tasks,sfn,mcp_host,variables,outputs}.tf`, `infra/terraform/mcp_host.tftpl`, `infra/terraform/terraform.tfvars.example`, `scripts/deploy.sh`, `.github/workflows/{terraform,terraform-destroy}.yml`, `docker/aurum.Dockerfile`, `docker-compose.modeling.yml` | `uv sync --locked --no-build --group modeling --group mcp --group paper --group backtesting` && `terraform -chdir=infra/terraform fmt -check -recursive` && `terraform -chdir=infra/terraform init -backend=false && terraform -chdir=infra/terraform validate` |

### Post-Merge Integration Gate

Run once after all four workers merge:

```bash
uv sync --locked --no-build --group modeling --group mcp --group paper --group backtesting
uv run --no-sync ruff check src/ main.py
uv run --no-sync pytest tests/ -v
DBT_PROFILES_DIR="$PWD/docker/dbt" \
  AURUM_LAKE_BUCKET=aurum-lake-validation \
  AURUM_ATHENA_STAGING_DIR=s3://aurum-lake-validation/athena-results/pipeline/ \
  uv run --group dbt dbt parse --project-dir src/transformation/aurum_dwh
terraform -chdir=infra/terraform fmt -check -recursive -diff
terraform -chdir=infra/terraform init -backend=false && terraform -chdir=infra/terraform validate
```

---

## 10. User-Side Deployment, Backfill & RDS Decommission Checklist

### 10.1 Pre-Deploy Configuration (Local + GitHub)

- [ ] Update repo-root `.env` with `AWS_REGION`, `AURUM_LAKE_BUCKET`, `AURUM_ATHENA_WORKGROUP=aurum-pipeline`, `AURUM_ATHENA_STAGING_DIR=s3://aurum-lake-<acct>/athena-results/pipeline/`, `AURUM_GLUE_CATALOG=awsdatacatalog`, and remove stale Postgres vars once RDS is gone.
- [ ] Update `infra/terraform/terraform.tfvars` (set `rds_enabled = true` for staged cutover, or `rds_enabled = false` for cold deploy; keep `sec_user_agent` and `alert_email`).
- [ ] Verify GitHub repository secrets: `TF_VAR_SEC_USER_AGENT` and `TF_VAR_ALERT_EMAIL` remain required; `TF_VAR_DB_PASSWORD` and `TF_VAR_MCP_PASSWORD` are only needed while `rds_enabled = true`.
- [ ] Update local `~/.dbt/profiles.yml` `aurum_dwh` target to match `docker/dbt/profiles.yml` if running `dbt` outside Docker.
- [ ] Delete stale Postgres-sourced cache files under `data/training/*.parquet` before the first Athena training run.

### 10.2 Staged Cutover vs Cold Deploy

- **Staged Cutover (recommended for an existing live RDS):**
  1. Deploy with `rds_enabled = true` first so `aurum-lake-<acct>`, Glue databases, Athena workgroups, and updated task definitions come up while RDS stays online as fallback.
  2. Complete the 8-step backfill and verification sequence below.
  3. Set `allow_destroy = true` on a targeted apply (or take a final RDS snapshot via `final_snapshot_identifier`), then flip `rds_enabled = false` and apply to decommission RDS and stop the ~$118/mo bill.
- **Cold Account Deploy:** set `rds_enabled = false` from step 1 and skip RDS teardown.

### 10.3 AWS Backfill & Verification Order

1. **Deploy infra + images:** merge to `main` (or run `make tf-apply` locally) to create the S3 lake bucket, 4 Glue DBs, 2 Athena workgroups, IAM policies, and push `<sha>` and `mcp-<sha>` images to ECR.
2. **Backfill market data (override memory for full 2000–today pull):** run `aurum-ingest-market` with `--overrides` (e.g., 4096 CPU / 16384 MB) so `landing/ohlcv_1d/` and `landing/ohlcv_1min/` populate and register in `aurum_landing`.
3. **Backfill EDGAR statements:** run `aurum-ingest-edgar` (serial across 6 configs, ~27 min) to populate `landing/*_stmts_*` in `aurum_landing`.
4. **Build Iceberg medallion:** run `aurum-dbt` (`dbt seed && dbt build`) and confirm all 20 Iceberg models and dbt tests pass with zero `HIVE_TOO_MANY_OPEN_PARTITIONS` or `Decimal` errors.
5. **Run modeling pipeline:** run `aurum-monthly-train` (`full` → `evaluate` → `select-features` → `dbt seed --select selected_features && dbt build --select mart_feature_summary` → `narrow` → `evaluate` → `compare` → `backtest` → `export`) and verify `UNLOAD` cleans up `s3://${AURUM_LAKE_BUCKET}/athena-unload/`.
6. **Verify MCP over SSM tunnel:** run `scripts/mcp-tunnel.sh`, then verify:
   - `list_tables("aurum_gold")` and `describe_table("mart_features", "aurum_gold")` succeed.
   - `run_query("SELECT COUNT(*) FROM aurum_gold.mart_stock_screener")` returns 503 (or current universe count).
   - `run_query("SELECT * FROM aurum_landing.ohlcv_1d LIMIT 1")` fails with IAM AccessDenied (confirms read-only scope excludes `aurum_landing` and `aurum_bronze`).
   - `run_query("DELETE FROM aurum_gold.mart_stock_screener")` is rejected by both `check_select` and IAM.
   - `get_decisions(limit=10)` and `score_symbols(["AAPL", "MSFT"])` return live rankings via `aurum-mcp-readonly`.
7. **Decommission RDS (staged cutover only):** take an optional final snapshot (`aws rds create-db-snapshot`), set `rds_enabled = false`, run `terraform apply`, and confirm `aws rds describe-db-instances` shows no `aurum` instance.
8. **Verify SNS & Budget:** confirm `aurum-alerts` SNS subscription is active and the AWS Budget ceiling reflects `monthly_budget_usd = 25`.

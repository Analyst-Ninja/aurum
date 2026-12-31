# AURUM — Ingestion Framework Guide

> A developer's map of how datasources and feeds are built, wired, and run.
> This document describes the code that exists today in `src/ingestion/`. The target
> architecture (Kafka, Snowflake, ML, MCP) lives in `docs/architecture/TECHNICAL_SPEC.md`.

---

## 1. The one-sentence mental model

A **datasource** knows how to read from one API or write to one store. A **feed** is the workflow: it asks the output datasource for watermarks, asks the input datasource for data, transforms it, stamps run metadata, and writes it back out. Both are chosen **by name from a YAML config** through a registry, so a new source is a new class plus a new file — never new wiring code.

```
        knows the API / store            knows the workflow
      ┌────────────────────────┐       ┌────────────────────────┐
      │      Datasource        │◄──────│         Feed           │
      │ read_data / write_data │ used  │ watermarks → process   │
      └────────────────────────┘  by   └────────────────────────┘
```

---

## 2. How the pieces connect

```mermaid
flowchart TB
    subgraph entry ["Entry point"]
        CLI["src/ingestion/cli.py<br/>--config --run_date --full_load"]
        RUN["runner.run_feed()<br/>reads YAML, imports modules"]
    end

    subgraph reg ["Registry + factory"]
        REGY["registory.py<br/>DATASOURCE_REGISTRY / FEED_REGISTRY"]
        FAC["factory.py<br/>create_feed() / create_datasource()"]
    end

    subgraph feeds ["Feed layer — one process() per dataset"]
        FEED["BaseFeed.run(run_date, full_load)"]
    end

    subgraph ds ["Datasource layer"]
        IN["input_datasource<br/>yahoo_ohlcv · edgar_financials"]
        OUT["output_datasource<br/>athena (default) · postgres (legacy)"]
    end

    API["Yahoo Finance / SEC EDGAR"]
    LAKE[("S3 landing/ + Glue aurum_landing<br/>ohlcv_1d, income_stmts_*, ...")]

    CLI --> RUN --> FAC
    REGY --> FAC
    FAC -->|"config type"| FEED
    FEED --> IN
    FEED --> OUT
    IN -->|"read_data()"| API
    OUT -->|"get_watermarks() / write_data()"| LAKE
```

**Read it top to bottom:** the CLI hands a YAML path to the runner → the runner imports every feed/datasource module so their decorators register → the factory looks up `config["type"]` → the feed builds its own input and output datasources from the nested config blocks → `run()` executes one pass.

---

## 3. The two contracts

Both are ABCs, not protocols — subclass them.

| Contract | Abstract methods | Who implements it today |
|----------|------------------|-------------------------|
| `BaseDatasource` (`datasources/base_datasource.py`) | `read_data(run_date, watermarks) -> DataFrame`, `write_data(run_date, df)` | `OHLCVDataSource`, `FinancialStmtsDatasource`, `AthenaDataSource`, `PostgresDataSource` |
| `BaseFeed` (`feed/base_feed.py`) | `process(df) -> DataFrame` | `Ohlcv1d`, `Ohlcv1min`, the six `*Statements` feeds |

Every datasource implements **both** methods, but only one side does real work: API sources stub `write_data` with `...`, and storage sinks stub `read_data`. The default sink is **`AthenaDataSource`** (`datasources/storage/athena.py`, `@register_datasource("athena")`, pure `boto3` + `pyarrow` with zero dependency on `src.utils.athena`), which writes Snappy Parquet to `s3://<bucket>/landing/<table>/`, registers and evolves Glue `EXTERNAL_TABLE` metadata in `aurum_landing`, normalizes column names to `snake_case` at the sink boundary, and exposes `get_watermarks`, `get_max_value`, `truncate`, `connect`, and `disconnect`. Legacy **`PostgresDataSource`** remains in `datasources/storage/db.py` for backward compatibility (its `Database` ABC declares those sink helpers abstract).

`BaseFeed` owns the entire run loop — metrics, execution id, PK stamping, error handling. A feed subclass writes **only** `process()`.

---

## 4. What each file does

```
src/ingestion/
├── cli.py                        # argparse entry point: --config / --run_date / --full_load
├── runner.py                     # read_config → create_feed → feed.run(); imports every
│                                 #   feed + datasource module so decorators fire (F401 ignored)
├── freshness.py                  # staleness gate: skips feeds whose MAX(run_date) is recent
├── truncate.py                   # empties one landing prefix/table (gated by freshness.py)
│
├── factory/
│   ├── registory.py              # DATASOURCE_REGISTRY / FEED_REGISTRY + the two decorators
│   └── factory.py                # create_datasource(config) / create_feed(config) by "type"
│
├── datasources/
│   ├── base_datasource.py        # BaseDatasource ABC
│   ├── api/                      # read side
│   │   ├── yahoo/ohlcv.py        # @register_datasource("yahoo_ohlcv") — yfinance batch history
│   │   └── edgar/
│   │       ├── financial_stmts.py  # @register_datasource("edgar_financials") — income /
│   │       │                       #   cashflow / balance_sheet, annual or quarterly
│   │       └── income_stmts.py     # superseded by financial_stmts.py; not imported by runner,
│   │                               #   so "edgar_income_stmts" never registers
│   └── storage/
│       ├── athena.py             # DEFAULT: @register_datasource("athena") AthenaDataSource
│       │                         #   (pure boto3 + pyarrow, Snappy Parquet → S3, Glue EXTERNAL_TABLE)
│       └── db.py                 # LEGACY: Database ABC + @register_datasource("postgres")
│                                 #   PostgresDataSource (SQLAlchemy, to_sql append)
│
├── feed/
│   ├── base_feed.py              # BaseFeed ABC — the run loop
│   ├── stock_market.py           # ohlcv_1d, ohlcv_1min
│   └── financial_stmts_feed.py   # income / cashflow / balance_sheet × yearly / quarterly
│
└── configs/
    ├── yahoo/ohlcv_1d.yaml, ohlcv_1min.yaml
    └── edgar/{income,cashflow,balance_sheet}_statements_{yearly,quarterly}.yaml

src/utils/
├── config_reader.py              # read_config(Path) -> dict (yaml.safe_load)
├── env.py                        # load_env() (repo-root .env) + get_sec_user_agent()
└── symbols.py                    # get_snp500_symbols() (Wikipedia), get_sec_symbols() (SEC)
```

> **Registration gotcha.** A decorator only runs when its module is imported. `runner.py` imports
> every feed and datasource module for exactly this reason — its unused imports are deliberate and
> `F401` is silenced for that file in `pyproject.toml`. **Add your import there or the factory will
> raise `Feed type ... not supported`.**

---

## 5. A run, step by step

```bash
# full load (the default)
uv run python -m src.ingestion.cli -c src/ingestion/configs/yahoo/ohlcv_1d.yaml

# incremental — resume from each symbol's watermark
uv run python -m src.ingestion.cli -c src/ingestion/configs/yahoo/ohlcv_1d.yaml -f False
```

```mermaid
sequenceDiagram
    participant C as cli.py
    participant R as runner.run_feed
    participant F as Feed — BaseFeed
    participant O as AthenaDataSource
    participant I as OHLCVDataSource
    participant Y as Yahoo API

    C->>R: run_feed(config_path, run_date, full_load)
    R->>R: read_config(yaml) → factory.create_feed(config)
    R->>F: run(run_date, full_load)
    alt incremental — full_load is False
        F->>O: get_watermarks(group_by="SYMBOL", date_column="DATE")
        O-->>F: {AAPL: 2026-08-29, ...}   (empty dict if Glue table missing)
    end
    F->>I: read_data(run_date, watermarks)
    I->>I: get_snp500_symbols, group symbols by next start date
    loop each start-date group, batched by batch_size
        I->>Y: yf.Tickers(chunk).history(start, end, interval)
        Y-->>I: multi-index price frame
        I->>I: _normalize() → long-form (date, symbol, fields)
    end
    I-->>F: concatenated DataFrame (empty → SUCCESS_NO_DATA, run ends)
    F->>F: process(df) — uppercase columns, drop INDEX
    F->>F: _add_write_metadata() — RUN_DATE, EXECUTION_ID, MD5_HASH
    F->>O: write_data(run_date, df)  → snake_case, Snappy Parquet → S3, ensure/evolve Glue table
    F-->>R: metrics dict
```

The **incremental behaviour** lives in the grouping step: a symbol whose watermark is already at or past `run_date` is skipped entirely — zero API calls. A missing landing table makes `get_watermarks` return `{}` (logged, not raised), so the first run naturally behaves as a full load.

### The staleness gate

A feed that carries `min_refresh_gap_days` in its YAML is checked **before** anything is
fetched. `src/ingestion/freshness.py` reads `MAX(run_date)` (via `get_max_value("RUN_DATE")`) from the landing table via Athena and
compares it to the run date:

| Landing table | Gap vs `run_date` | Outcome |
|---|---|---|
| missing, or empty, or `RUN_DATE` unparseable | — | runs (nothing to be fresh) |
| loaded | `>= min_refresh_gap_days` | runs |
| loaded | `< min_refresh_gap_days` | `execution_status = "SKIPPED_FRESH"`, `row_count = 0`, exit 0 |

`SKIPPED_FRESH` is a **success** — `cli.py` only exits non-zero on `FAILED`, so a skip
leaves the `&&` chain and Step Functions green.

This exists for EDGAR. Those configs are `full_load: true` with no watermark to resume
from, so every run re-pulls the whole history — ~1.9M rows, ~27 minutes across the six
statement configs — against a source that only moves when a company files. The six EDGAR
configs set `min_refresh_gap_days: 10`; the market feeds omit the key and are never gated,
because their watermarks already make a same-day rerun nearly free.

**`src/ingestion/truncate.py` is gated by the same check, and is gated first.** Truncating
empties the table the gate measures, so a truncate that ran while the feed skipped would
make every later run look stale and the gate would never fire again. `truncate` takes
`-d/--run_date` for that reason and returns `None` when it skips.

---

## 6. Config is the whole wiring

One YAML fully describes a run. There is no per-feed Python wiring.

```yaml
feed_name: "ohlcv_1d"          # label for logs/metrics
type: "ohlcv_1d"               # → FEED_REGISTRY key
full_load: false               # informational only — the CLI -f value is what runs
watermark_group_by: "SYMBOL"   # passed to get_watermarks()
watermark_date_column: "DATE"
# min_refresh_gap_days: 10     # optional staleness gate — skip the run when the landing
#                              # table's newest RUN_DATE is younger than this. Omitted
#                              # here: the market feeds are watermarked. Set on EDGAR.

input_datasource:
  type: "yahoo_ohlcv"          # → DATASOURCE_REGISTRY key
  name: "ohlcv_1d_source"
  interval: "1d"               # datasource-specific tunables, read via config.get()
  batch_size: 100
  sleep_seconds: 10
  history_floor: "2000-01-01"  # start date when a symbol has no watermark

output_datasource:
  type: "athena"
  name: "ohlcv_1d_sink"
  region_env: "AWS_REGION"              # ← env var NAMES, not values (os.getenv at runtime)
  bucket_env: "AURUM_LAKE_BUCKET"
  staging_dir_env: "AURUM_ATHENA_STAGING_DIR"
  workgroup_env: "AURUM_ATHENA_WORKGROUP"
  catalog_env: "AURUM_GLUE_CATALOG"
  database_env: "AURUM_ATHENA_DB_LANDING"
  database: "aurum_landing"
  s3_prefix: "landing"
  table: "ohlcv_1d"
  primary_key: "MD5_HASH"               # column that receives the hash
  cols_for_pk:                          # required — hashed to build the deterministic key
    - "SYMBOL"
    - "DATE"
```

All 8 live configs (`configs/yahoo/*.yaml` and `configs/edgar/*.yaml`) use `type: "athena"`. EDGAR configs swap the input block for `type: edgar_financials` with `stmt_type`
(`income` | `cashflow` | `balance_sheet`), `period` (`annual` | `quarterly`), `periods`,
`max_workers`, `timeout`, and key on `["SYMBOL", "QTR", "CONCEPT"]` (or `"FY"` for yearly configs).

Environment variables live in `.env` at the repo root and are referenced **by name**:

```
SEC_USER_AGENT=AURUM-Project you@example.com
AWS_REGION=us-east-1
AURUM_LAKE_BUCKET=aurum-lake-<account_id>
AURUM_ATHENA_WORKGROUP=aurum-pipeline
AURUM_ATHENA_STAGING_DIR=s3://aurum-lake-<account_id>/athena-results/pipeline/
AURUM_GLUE_CATALOG=awsdatacatalog
```

(Legacy `PostgresDataSource` configs use `type: "postgres"` with `HOST`, `PORT`, `AURUM_USERNAME`, and `AURUM_PASSWORD`.)

> **Gotcha:** `*_env` fields (and legacy `config["username"]`) hold the *name of an environment variable*, resolved via `os.getenv` at runtime. Putting a literal bucket name or username in the `*_env` field yields `None` at lookup time.

---

## 7. Conventions the framework assumes

- **Uppercase in feeds, `snake_case` at the Athena sink boundary.** Every `process()` uppercases the frame's columns, and configs (`cols_for_pk`, `watermark_group_by`, `watermark_date_column`) use uppercase names. `AthenaDataSource` normalizes column names to `snake_case` on write (`"ADJ CLOSE"` → `adj_close`), watermark lookup, and freshness checks — preserving bit-for-bit identical `md5_hash` values from `BaseFeed._add_write_metadata`. It also casts timestamps to UTC-naive `timestamp[us]` (Athena rejects `timestamp[ns]`) and `large_string`/`object`/null columns to `string`. Legacy `PostgresDataSource` quotes uppercase identifiers directly.
- **Deterministic primary key.** `_add_write_metadata` builds
  `md5("COL=value||COL=value")` over `cols_for_pk` (nulls become `<NULL>`) into the
  `primary_key` column, alongside `RUN_DATE` and `EXECUTION_ID`. Missing key columns raise.
- **`run()` never raises.** Failures are caught, logged, and returned as
  `execution_status: FAILED` in the metrics dict — check the return value; a zero exit code does
  not mean the load succeeded.
- **Watermark identifiers are validated,** not parameterised (SQL identifiers can't be bound), so
  table/schema/column names must be alphanumeric + underscore.
- **EDGAR / Wikipedia need an honest `User-Agent`** — SEC is capped at 10 req/s. Every API
  datasource pulls it from `SEC_USER_AGENT` via `src/utils/env.get_sec_user_agent()`, which raises
  if the variable is unset. `symbols.py` still takes it as an argument.
- **Full load is the default.** `--full_load` / `-f` takes an explicit `True` or `False`
  (`true/yes/1` and `false/no/0` also parse; anything else is an argparse error) and defaults to
  `True`, so a bare run re-pulls history. Pass `-f False` to run incrementally from the watermarks.
  The `full_load` key in the YAML is **not** read — the CLI value is the only one that reaches
  `BaseFeed.run`.

---

## 8. How to add a new datasource

Example: adding a news source.

**1. Datasource** — `src/ingestion/datasources/api/news/headlines.py`:

```python
@register_datasource("news_headlines")
class HeadlinesDatasource(BaseDatasource):
    def read_data(self, run_date: str, watermarks: Dict[str, date]) -> pd.DataFrame:
        ...          # honour watermarks; return a tidy frame

    def write_data(self, run_date: str, data: pd.DataFrame) -> None:
        ...          # not required for an API source
```

**2. Feed** — `src/ingestion/feed/news_feed.py`:

```python
@register_feed("news_sentiment")
class NewsSentiment(BaseFeed):
    def process(self, data: pd.DataFrame) -> pd.DataFrame:
        data.columns = [c.upper() for c in data.columns]
        return data
```

**3. Config** — `src/ingestion/configs/news/sentiment.yaml`, with `type: news_sentiment`, the
input block pointing at `news_headlines`, and an output block naming the landing table plus
`cols_for_pk`.

**4. Wire the imports** — add both modules to the import block in `src/ingestion/runner.py`.

**5. Run it** — `uv run python -m src.ingestion.cli -c src/ingestion/configs/news/sentiment.yaml`.

You touch one datasource file, one feed file, one YAML, and one import line — nothing in
`base_feed.py`, `factory/`, or any other source.

---

## 9. Why it's built this way

| You want to… | You change… | You do NOT touch… |
|--------------|-------------|-------------------|
| Land in Kafka/Snowflake/Postgres instead of Athena | swap `output_datasource.type` (e.g. `"postgres"` is already kept) or add a new `@register_datasource(...)` | any feed, any API source |
| Replace yfinance (it broke again) | one datasource class | feeds, sinks, configs |
| Add a new dataset from an existing API | a feed + a YAML | the datasource |
| Run incrementally instead of a full backfill | pass `-f False` | code |
| Change the universe (S&P rebalance) | `src/utils/symbols.py` | everything else |
| Change the dedup key | `cols_for_pk` in the YAML | code |

---

## 10. Known rough edges

Worth knowing before you build on this:

- `AthenaDataSource.write_data` uploads a new Snappy Parquet file on every write (and legacy `Database.write_data` appends with `to_sql`), so the MD5 key is computed but **not** enforced as a uniqueness constraint at landing — re-running the same window appends duplicate rows. `aurum_bronze` deduplicates on `md5_hash`, and EDGAR runs `truncate.py` (batched S3 `delete_objects` in chunks of 1,000, preserving Glue table metadata) before reloading.
- `src/ingestion/schema/` is empty; there is no schema validation layer yet (Glue evolves schemas additively on write via `glue.update_table`).
- Ingestion has a unit-test suite under `tests/ingestion/`, and CI runs it. It does not hit the network.

### Skipping fresh tables and emptying before a reload

Because the sink appends and the EDGAR configs reload everything, two small modules make a re-run safe:

- `src/ingestion/freshness.py` — a config with `min_refresh_gap_days` (the six EDGAR configs set `10`) is checked
  before any fetch. It reads `MAX(run_date)` (via `get_max_value("RUN_DATE")`) from the landing table; if the gap to `run_date` is smaller than the
  threshold, the feed returns `execution_status="SKIPPED_FRESH"`, `row_count=0` and **exits 0** (the CLI exits
  non-zero only on `FAILED`). A missing, empty or unparseable table counts as stale, so a first load is never gated.
  Market configs omit the key and are never gated.
- `src/ingestion/truncate.py` — `python -m src.ingestion.truncate -c <config> [-d RUN_DATE]` empties one feed's landing
  S3 prefix (or Postgres table for legacy configs), applying the same staleness check first (an ungated truncate would reset the value the gate measures). The
  AWS EDGAR task runs it per config, immediately before that config's load, so a failure halfway leaves one table
  empty rather than six.

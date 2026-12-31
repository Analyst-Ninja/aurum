# MCP server — a read-only SQL window onto the gold marts

> **As built.** FastMCP server in `src/mcp/` over **Amazon Athena (Engine v3) + AWS Glue + Apache
> Iceberg** (`aurum_gold`, `aurum_silver`), using `src/utils/athena.py` (`AthenaClient`) on the
> `aurum-mcp-readonly` workgroup. Runs locally over stdio or hosted over streamable-HTTP (see
> *Hosting on EC2*). Six tools: four SQL/catalog tools plus two that serve inference decisions.
> Replaced the earlier Postgres (`psycopg2`/`asyncpg`) backend in Dec 2026.

## Shape

| Module | Job |
|---|---|
| `src/mcp/server.py` | FastMCP app: six tools and the `aurum://catalog` resource. `python -m src.mcp.server` |
| `src/mcp/db.py` | Athena client wrapper (`src/utils/athena.py`), `run_select()`, `check_select()` guard, env config |
| `src/mcp/catalog.py` | In-memory table catalog: dbt docs files, live `information_schema.columns` fallback |

## Tools

| Tool | Returns |
|---|---|
| `list_tables(schema="aurum_gold")` | table, description, column count |
| `describe_table(table, schema="aurum_gold")` | columns (name, type, description); live lookup on a cache miss |
| `run_query(sql, max_rows=1000)` | columns, rows, row_count, truncated, elapsed_ms |
| `refresh_catalog()` | reloads the catalog after a dbt build |
| `get_decisions(asof=None, action=None, limit=50, version=None)` | BUY / SELL / HOLD for the S&P 500 from the newest narrowed run (`latest-narrow`); `action` filters to one label; carries a `caveat` field about the weak signal |
| `score_symbols(symbols, asof=None, version=None)` | decision, decile (1-10) and score for named tickers, ranked against the full day's universe so it matches `get_decisions` |

The two decision tools import `src.inference` and `src.modeling` lazily, so they need the `modeling` group
(`uv run --group mcp --group modeling ...`) and a trained model under `models/`. The SQL tools start without
LightGBM. See [`../inference/inference.md`](../inference/inference.md). Lumibot (used by `src/paper`'s
cross-check) needs `mcp<2` while this server is written for mcp 2.x, which is why that engine runs in a child
process; see [`../paper/paper-trading.md`](../paper/paper-trading.md).

`AthenaClient.query_rows` handles the Athena submit/poll loop internally and cancels timed-out queries via
`stop_query_execution`. The connected client writes the SQL; there is no LLM in the server.

## Catalog

Loaded once, on first use, and held in memory. Types come from `target/catalog.json`, descriptions from
`target/manifest.json`. `target/` is gitignored, so on a fresh clone, in CI or in the container the files are
absent: the catalog is then filled by one validated Trino `information_schema.columns` query. A table the files
do not know is looked up the same way and cached. Run `refresh_catalog` after `dbt build` / `dbt docs generate`.

## Safety — IAM and workgroup do the work

1. **Workgroup enforcement.** Queries run on `AURUM_MCP_WORKGROUP` (default `aurum-mcp-readonly`) with
   `enforce_workgroup_configuration = true` and a **1 GB per-query bytes-scanned cutoff** (~$0.005/query max).
2. **Least-privilege IAM (`aurum-mcp`).**
   - Athena: `StartQueryExecution`, `StopQueryExecution`, `GetQueryExecution`, `GetQueryResults`, `GetWorkGroup` on `aurum-mcp-readonly` only.
   - Glue: read-only (`GetDatabase*`, `GetTable*`, `GetPartition*`) on `aurum_gold` and `aurum_silver` only — zero access to `aurum_landing` or `aurum_bronze`, and no write actions.
   - S3 data lake: read-only on `warehouse/aurum_gold/*` and `warehouse/aurum_silver/*`; read/write on `athena-results/mcp/*` only.
   - S3 artifacts: read-only on `artifacts/runs/*` (for the decision tools).
3. **Timeout cancellation.** `AURUM_MCP_TIMEOUT_MS` (default 30 s) cancels in-flight queries via
   `stop_query_execution` in `AthenaClient`.
4. **Pre-flight SQL screen (`check_select`).** Accepts one statement starting with
   `ALLOWED_FIRST_WORDS` (`select`, `with`, `explain`, `show`, `describe`), and rejects queries containing any
   word in `WRITE_WORDS` (`insert`, `update`, `delete`, `merge`, `drop`, `create`, `alter`, `truncate`,
   `grant`, `revoke`, `copy`, `into`, `call`, `do`, `lock`, `vacuum`, `reindex`, `cluster`, `refresh`,
   `comment`, `set`, `reset`, **`unload`**, **`msck`**, **`optimize`**, **`prepare`**, **`execute`**,
   **`deallocate`**, **`use`**) after stripping comments and quoted literals. It exists for readable errors;
   IAM and the workgroup are the actual security boundary.
5. **Schema allowlist.** Catalog tools restrict access to `AURUM_MCP_SCHEMAS` (default `aurum_gold`; EC2 sets
   `aurum_gold,aurum_silver`).

Rows are fetched up to `max_rows + 1` so `truncated` is a fact and a 2.9M-row mart is never pulled into
memory. Errors return a clean message plus Athena query execution ID and state; details go to stderr only.
stdout is the JSON-RPC stream, so nothing else may print to it.

## Configuration

Shared Athena/AWS settings: `AWS_REGION` (`us-east-1`), `AURUM_LAKE_BUCKET`, `AURUM_ATHENA_WORKGROUP`,
`AURUM_ATHENA_STAGING_DIR`, `AURUM_GLUE_CATALOG` (`awsdatacatalog`).

MCP-specific settings: `AURUM_MCP_WORKGROUP` (default `aurum-mcp-readonly`, falls back to
`AURUM_ATHENA_WORKGROUP`), `AURUM_MCP_STAGING_DIR` (falls back to `AURUM_ATHENA_STAGING_DIR` + `/mcp`),
`AURUM_MCP_SCHEMAS` (default `aurum_gold`; EC2 sets `aurum_gold,aurum_silver`), `AURUM_MCP_MAX_ROWS` (`1000`),
`AURUM_MCP_TIMEOUT_MS` (`30000`), `AURUM_MCP_DBT_TARGET` (the dbt `target/` dir).

Transport: `AURUM_MCP_TRANSPORT` (`stdio` default, or `streamable-http`), `AURUM_MCP_LISTEN_HOST` (`127.0.0.1`),
`AURUM_MCP_LISTEN_PORT` (`8000`). The HTTP transport has **no authentication**, so `listen_config()` refuses
a non-loopback host unless `AURUM_MCP_ALLOW_PUBLIC_BIND=1`. In HTTP mode `main()` warms the catalog before
serving; an unreachable warehouse at boot logs a warning instead of stopping the server.

## Run

```bash
uv sync --group mcp
uv run --group mcp mcp dev src/mcp/server.py        # inspector
uv run --group mcp pytest tests/mcp -v
```

`.mcp.json` registers it as `aurum` for Claude Code. Not built: convenience tools (`compare_peers` etc.).

## Hosting on EC2

One `t3.micro` runs the slim image (`docker build --target mcp -f docker/aurum.Dockerfile .`, tagged
`mcp-<sha>` in the same immutable ECR repo by `terraform.yml`). Terraform is `infra/terraform/mcp_host.tf`; set
`mcp_enabled = false` to tear it down.

- **Private by construction.** The server binds the instance's loopback, the security group has no ingress rules,
  and the only way in is an SSM Session Manager port-forward (IAM-gated; no key pair, domain or load balancer):
  ```bash
  AWS_PROFILE=aurum scripts/mcp-tunnel.sh
  ```
  (or `terraform output mcp_port_forward_command`), then point `.mcp.json` at
  `{"aurum": {"type": "http", "url": "http://127.0.0.1:8000/mcp"}}`. Needs the AWS CLI and the Session Manager
  plugin locally. claude.ai connectors cannot use this; that would need a public hostname, TLS and a token verifier.
- **Athena access (no DB credentials).** The instance profile (`aurum-mcp`) grants read-only Athena on
  `aurum-mcp-readonly`, Glue read-only on `aurum_gold` and `aurum_silver`, S3 read-only on
  `warehouse/aurum_{gold,silver}/*`, S3 read/write on `athena-results/mcp/*`, and S3 read on
  `artifacts/runs/*`. There is no database password or port-5432 security group rule when `rds_enabled = false`.
- **Catalog.** No dbt artifacts on the host: the catalog is one live `information_schema.columns` query, held in
  memory (no disk cache). Names and types only, no descriptions. `refresh_catalog` reloads it after a `dbt build`.
- **Rollout.** A new `mcp-<sha>` tag changes `user_data`, which replaces the instance (a couple of minutes of
  downtime). The ECR lifecycle policy keeps the last three `mcp-` images separately from the ECS images.

### Setup & Verification

1. **Deploy.** Merge to `main` (or run `scripts/deploy.sh apply`); Terraform creates the `aurum-mcp` role,
   EC2 instance, and Athena/Glue/S3 IAM policies (`mcp_schemas = "aurum_gold,aurum_silver"`). Check it
   registered with SSM: `aws ssm describe-instance-information`.
2. **Connect.** Open the port-forward:
   ```bash
   AWS_PROFILE=aurum scripts/mcp-tunnel.sh
   ```
   and start Claude Code; `.mcp.json` points at `http://127.0.0.1:8000/mcp`.
3. **Verify.** Call `list_tables` for `aurum_silver` and `aurum_gold`. An empty `aurum_gold` list means dbt
   gold has not been built yet, not an IAM problem.

| Symptom | Cause |
|---|---|
| `AccessDeniedException` on Glue or S3 | Query referenced `aurum_landing`, `aurum_bronze`, or a prefix outside `warehouse/aurum_{gold,silver}/*` and `athena-results/mcp/*`. |
| `BYTES_SCANNED_LIMIT_EXCEEDED` | Query exceeded the 1 GB scan cutoff on `aurum-mcp-readonly`. Filter by date/symbol or select fewer columns. |
| `Athena query failed (CANCELLED ...)` or timeout | Query exceeded `AURUM_MCP_TIMEOUT_MS` (30 s) and was stopped via `stop_query_execution`. |
| `Not a read query: contains ...` | Blocked by `check_select()` (`WRITE_WORDS`, e.g. `UNLOAD`, `MSCK`, `OPTIMIZE`, `PREPARE`, `EXECUTE`, `DEALLOCATE`, `USE`). |
| `list_tables` returns `[]` for `aurum_gold` | dbt gold has not been built yet. |
| Tunnel returns HTTP 400 | Port-forward is up but the host container is not; check `systemctl status aurum-mcp` via SSM session. |

`aurum_gold` holds the ML-ready marts and `aurum_silver` holds the typed `stg_*` staging and `int_*` feature
models behind them, so `aurum_silver` serves as the intermediate-step check alongside `aurum_gold`.

*(Legacy note: `infra/sql/mcp_readonly_role.sql` and SSM parameters `/aurum/mcp_username` /
`/aurum/mcp_password` apply only when `var.rds_enabled = true` for legacy Postgres rollback.)*

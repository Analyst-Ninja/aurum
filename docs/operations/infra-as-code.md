# AURUM — Infrastructure as Code (Terraform)

**Version:** 3.0
**Updated:** 2026-12-31
**Status:** Built and deployed on **Amazon Athena + S3 + AWS Glue + Apache Iceberg (`dbt-athena`)**;
legacy RDS PostgreSQL is gated behind `var.rds_enabled = false`.
**Related:** [`../infra/aws-deployment-plan.md`](../infra/aws-deployment-plan.md) (what runs and why) ·
[`cicd.md`](cicd.md) (how it ships) · [`../security/risks.md`](../security/risks.md)

---

## 1. What Terraform manages

Everything AURUM runs on, in AWS `us-east-1`, in two independent roots:

| Root | Path | State key | Purpose |
|---|---|---|---|
| Main stack | `infra/terraform/` | `aurum/terraform.tfstate` | the whole footprint below |
| Bootstrap | `infra/terraform/bootstrap/` | `aurum/bootstrap.tfstate` | GitHub OIDC provider + the `aurum-github-actions` role |

The bootstrap root is separate on purpose: destroying the main stack must never delete the role the
destroy run is using.

State lives in S3 bucket `aurum-tfstate-851459781998` (versioned, encrypted) with native locking
(`use_lockfile`, Terraform >= 1.10) — no DynamoDB table. The provider is `hashicorp/aws ~> 6.0`, and every
resource gets default tags `Project=aurum`, `ManagedBy=terraform`.

Not managed by Terraform: the state bucket itself (created by `scripts/deploy.sh bootstrap`), table DDL
(managed by ingestion and `dbt-athena`), and — only if `var.rds_enabled = true` — the legacy MCP read-only
Postgres role (see [`cicd.md`](cicd.md) §3).

## 2. File map (`infra/terraform/`)

| File | Contents |
|---|---|
| `versions.tf` | Terraform and provider pins, S3 backend, default tags |
| `variables.tf` | Every input and default (see §4) |
| `main.tf` | Default VPC and subnets, security groups, ECR repo + lifecycle policy, EFS + access points, S3 artifacts bucket, ECS cluster, CloudWatch log group, SSM parameters, SNS topic + email subscription, budget, task IAM role |
| `athena.tf` | S3 data lake bucket (`aurum-lake-<account_id>`), 4 Glue databases (`aurum_{landing,bronze,silver,gold}`), 2 Athena Engine v3 workgroups (`aurum-pipeline`, `aurum-mcp-readonly`) |
| `rds.tf` | Legacy Postgres 17 instance, subnet group, parameter group (gated behind `var.rds_enabled = false`) |
| `tasks.tf` | The four ECS task definitions (`aurum-ingest-market`, `aurum-ingest-edgar`, `aurum-dbt`, `aurum-train`) with shared Athena/Glue/S3 env vars |
| `sfn.tf` | The three Step Functions state machines, their IAM role, and the three EventBridge Scheduler schedules |
| `mcp_host.tf`, `mcp_host.tftpl` | The optional MCP host: `t3.micro` EC2, read-only Athena/Glue/S3 IAM profile, security group, systemd unit (`mcp_enabled`) |
| `outputs.tf` | Bucket/workgroup/Glue outputs, endpoints, and ready-made commands, including `mcp_port_forward_command` |
| `terraform.tfvars.example` | Template for the gitignored `terraform.tfvars` (local deploys only) |
| `bootstrap/` | `github_oidc.tf`, `variables.tf`, `outputs.tf`, `versions.tf` |

## 3. Resources

- **Network.** The default VPC, one subnet per AZ, no NAT: tasks take a public IP. Two security groups —
  `tasks` (no ingress) and `data` (2049 for EFS from the tasks). Port-5432 ingress rules (from tasks/MCP host
  and `db_ingress_cidrs`) exist only when `var.rds_enabled = true`.
- **Data lake (`athena.tf`).**
  - **S3 bucket `aurum-lake-<account_id>`**: public access blocked, SSE-S3 (`AES256`), lifecycle rules expiring
    `athena-results/` after 7 days (`lake_athena_results_retention_days`), `athena-unload/` after 1 day, and
    aborting incomplete multipart uploads after 7 days.
  - **4 Glue Data Catalog databases**: `aurum_landing` (raw external Snappy Parquet), `aurum_bronze`,
    `aurum_silver`, `aurum_gold` (Apache Iceberg managed by `dbt-athena`).
  - **2 Athena Engine v3 workgroups** (`enforce_workgroup_configuration = true`): `aurum-pipeline` (20 GB
    per-query cutoff, outputs to `athena-results/pipeline/`) and `aurum-mcp-readonly` (1 GB per-query cutoff,
    outputs to `athena-results/mcp/`).
- **RDS (legacy, `rds.tf`).** Postgres 17, gated behind `var.rds_enabled = false` and **not provisioned by
  default**. Kept for rollback only (`db.m7g.large`, 100 GB gp3, encrypted, single-AZ, 7-day backups).
- **ECR.** One repo, `aurum`, `IMMUTABLE`, scan on push. Lifecycle keeps the last 3 `mcp-` images and the last 3
  of everything else.
- **ECS.** Cluster `aurum` (Fargate), four task definitions that share one image, mount EFS at `/app/models`
  and `/app/data`, and receive shared Athena env vars (`AWS_REGION`, `AURUM_LAKE_BUCKET`,
  `AURUM_ATHENA_WORKGROUP`, `AURUM_ATHENA_STAGING_DIR`, `AURUM_GLUE_CATALOG`,
  `AURUM_ATHENA_DB_{LANDING,BRONZE,SILVER,GOLD}`). Logs go to `/ecs/aurum` (7-day retention).
  The `aurum-ecs-task` role grants Athena (`aurum-pipeline`), Glue CRUD on the four `aurum_*` databases, and
  S3 read/write on the data lake bucket, plus EFS mount/write, `sns:Publish`, and `s3:PutObject` on artifacts.

  | Task | vCPU / memory | Command |
  |---|---|---|
  | `aurum-ingest-market` | 2 / 8 GB | `ohlcv_1d` then `ohlcv_1min`, `-f False` |
  | `aurum-ingest-edgar` | 1 / 4 GB | six EDGAR configs, each truncate then load |
  | `aurum-dbt` | 2 / 4 GB | `dbt seed && dbt build` |
  | `aurum-train` | 8 / 32 GB | train, evaluate, select-features, dbt seed + narrow mart, narrowed train, evaluate, compare, backtest, export x2 |
- **Step Functions + Scheduler.** `aurum-daily-market` (`cron(30 22 ? * MON-FRI *)`), `aurum-semimonthly-edgar`
  (`cron(0 6 1,15 * ? *)`), `aurum-monthly-train` (`cron(0 12 1 * ? *)`), all UTC. Each ECS state is
  `ecs:runTask.sync`; a Catch publishes to SNS and then ends in a `Fail` state. Retries: market and dbt 2, EDGAR 1,
  train none. Timeouts 5400 s, train 10800 s. Details and rationale:
  [`../infra/aws-deployment-plan.md`](../infra/aws-deployment-plan.md).
- **EFS.** Encrypted, IA after 7 days, access points `/aurum/models` and `/aurum/data` (uid/gid 1000), a mount
  target per AZ.
- **S3 artifacts.** `aurum-artifacts-<account>`: private, AES256, 365-day expiry. The task role can only
  `PutObject` (the `export` step); the MCP host can read `runs/*`.
- **Secrets.** SSM parameter `sec_user_agent`. DB credentials (`db_username`, `db_password`, `mcp_username`,
  `mcp_password`) are created only when `var.rds_enabled = true`.
- **Alerts and cost.** SNS topic `aurum-alerts` with an email subscription (confirm the first email), and a
  monthly budget (`monthly_budget_usd`, default `25`). There are no CloudWatch alarms.
- **MCP host.** `t3.micro` on AL2023, runs the slim `mcp-<sha>` image under systemd on loopback `:8000`, no
  ingress, reached by SSM port-forward (`AWS_PROFILE=aurum scripts/mcp-tunnel.sh` → `http://127.0.0.1:8000/mcp`).
  IAM role `aurum-mcp` grants read-only Athena (`aurum-mcp-readonly`), Glue read-only on `aurum_gold` and
  `aurum_silver` only, S3 read-only on `warehouse/aurum_{gold,silver}/*` + read/write on
  `athena-results/mcp/*`, and S3 read on `artifacts/runs/*`. Passes `AURUM_MCP_SCHEMAS=aurum_gold,aurum_silver`.
- **Bootstrap root.** OIDC provider for GitHub, role `aurum-github-actions` with `AdministratorAccess`. The trust
  policy allows exactly three subjects: `ref:refs/heads/main`, `environment:apply`, `environment:destroy`.

## 4. Variables worth knowing

| Variable | Default | Note |
|---|---|---|
| `image_tag`, `mcp_image_tag` | none | No default on purpose: the repo is immutable, so a floating tag never exists. `deploy.sh` sets both from the commit SHA |
| `rds_enabled` | `false` | Gates `rds.tf`, DB SSM parameters, and port-5432 SG rules; set `true` only for legacy Postgres rollback |
| `monthly_budget_usd` | `25` | Matches the Athena + Iceberg stack (~$13–$16/mo steady state); raise (e.g. `150`) if `rds_enabled = true` |
| `lake_athena_results_retention_days` | `7` | Lifecycle expiry for `athena-results/` in `aurum-lake-<account_id>` |
| `artifact_retention_days` | `365` | |
| `mcp_enabled` | `true` | `false` removes the EC2 host |
| `mcp_schemas` | `aurum_gold,aurum_silver` | Databases exposed to MCP catalog tools (enforced at IAM level on `aurum-mcp`) |
| `allow_destroy` | `false` | `true` drops RDS deletion protection (when enabled) and enables force-delete on ECR, S3 buckets, and Athena workgroups |
| `final_snapshot_identifier` | empty | empty means destroying RDS (when enabled) loses the data |
| `db_instance_class`, `db_publicly_accessible`, `db_ingress_cidrs`, `db_allocated_storage`, `db_max_allocated_storage` | `db.m7g.large` / `true` / `["0.0.0.0/0"]` / `100` / `100` | Legacy RDS settings; unused unless `rds_enabled = true` |
| `alert_email`, `sec_user_agent` (and legacy `db_password`, `mcp_password`) | secrets / no default | passed as `TF_VAR_*`, never `-var` |

## 5. Workflow

Everything goes through **`scripts/deploy.sh`**, so a local deploy and a CI deploy run the same steps. The
Makefile wraps it.

| Command | Make target | What it does |
|---|---|---|
| `deploy.sh bootstrap` | `make tf-bootstrap` | create the state bucket if missing, import an existing OIDC provider / role, apply the bootstrap root |
| `deploy.sh plan` | `make tf-plan` | `terraform plan` of the main stack, no image build |
| `deploy.sh apply` | `make tf-apply` | create ECR if absent → push the app image and `mcp-` image if their tags are missing → full apply |
| `deploy.sh destroy` | `make tf-destroy [FINAL_SNAPSHOT=name]` | apply `allow_destroy=true` to the guarded resources, then `terraform destroy` |
| (docker only) | `make build`, `login`, `push`, `print-tag` | build / push the app image by hand; `push` is the rollback path |

In CI, `terraform.yml` runs `validate` on PRs and pushes, and `apply` on merge to `main` behind a
reviewer-gated environment, authenticating with GitHub OIDC. A cold account needs one-time keys for
**Bootstrap AWS**. The full procedure, secrets, OIDC repair and destroy flow are in [`cicd.md`](cicd.md) §3.

`terraform.tfvars` (local secrets) and any `tfplan` file are gitignored.

## 6. Why the SEC egress question mattered

The original design said EDGAR could not run in the cloud because "SEC blocks cloud IPs". That was never
measured. Probed from a Fargate task in `us-east-1` on 2026-09-06 with the honest `SEC_USER_AGENT` from SSM,
`www.sec.gov/cgi-bin/browse-edgar`, `data.sec.gov/submissions/...` and `data.sec.gov/api/xbrl/...` all returned
**200**. What SEC enforces is the honest `User-Agent` and the 10 req/s cap, both of which the ingestion
framework respects, so EDGAR runs on ECS on a schedule like everything else.

## 7. Cost and security notes

- Migrating from RDS (`db.m7g.large`, ~$118/mo) to Athena + S3 + Glue + Iceberg cut steady-state spend to
  **~$13–$16/mo** (the `t3.micro` MCP host is the largest line at ~$9/mo); `monthly_budget_usd` defaults to
  `25`.
- With `rds_enabled = false`, no RDS instance or port-5432 ingress rule is provisioned. (The `0.0.0.0/0`
  convenience default on `db_ingress_cidrs` applies only if `rds_enabled = true`; see
  [`../security/risks.md`](../security/risks.md).)
- The MCP HTTP transport has no authentication of its own. Its only protection is network: loopback bind, no
  security-group ingress, SSM access gated by IAM — and its IAM role is strictly read-only on `aurum_gold` and
  `aurum_silver` with a 1 GB Athena scan cutoff.

## 8. Not built: the original plan

The 2026-07-12 design planned Terraform modules for Snowflake (database, schemas, warehouse, roles, grants),
Kafka topics, and Postgres roles and grants, with docker-compose running the Kafka, Postgres and Airflow
containers. None of it exists: there is no Snowflake provider, no Kafka and no `infra/docker-compose.yml`. If
Kafka or Snowflake land, they would add modules to the main root in the same style; the earlier layout and
dependency diagram are in git history (this file before 2026-10-25).

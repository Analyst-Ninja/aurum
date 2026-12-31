# Serverless data lake: S3 lake bucket, AWS Glue Data Catalog databases, and Amazon Athena
# Engine v3 workgroups. Replaces RDS PostgreSQL as AURUM's primary warehouse backend.
# See docs/warehouse/athena-migration-roadmap.md §2 and §8.1.

# --- S3 Data Lake Bucket -----------------------------------------------------------
#
# Kept separate from aws_s3_bucket.artifacts (published models and backtest reports).
# Prefix layout:
#   landing/<table>/                       raw Snappy Parquet (aurum_landing)
#   warehouse/aurum_bronze/<table>/<uuid>/ Iceberg tables (aurum_bronze; denied to MCP)
#   warehouse/aurum_silver/<table>/<uuid>/ Iceberg tables (aurum_silver; RO for MCP)
#   warehouse/aurum_gold/<table>/<uuid>/   Iceberg tables (aurum_gold; RO for MCP)
#   athena-results/pipeline/               aurum-pipeline query outputs (7d expiry)
#   athena-results/mcp/                    aurum-mcp-readonly query outputs (7d expiry)
#   athena-unload/<uuid>/                  transient UNLOAD Parquet (1d safety-net expiry)

resource "aws_s3_bucket" "lake" {
  bucket        = "${var.project}-lake-${data.aws_caller_identity.current.account_id}"
  force_destroy = var.allow_destroy
}

resource "aws_s3_bucket_public_access_block" "lake" {
  bucket = aws_s3_bucket.lake.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "lake" {
  bucket = aws_s3_bucket.lake.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "lake" {
  bucket = aws_s3_bucket.lake.id

  rule {
    id     = "expire-athena-results"
    status = "Enabled"

    filter {
      prefix = "athena-results/"
    }

    expiration {
      days = var.lake_athena_results_retention_days
    }
  }

  rule {
    id     = "expire-athena-unload"
    status = "Enabled"

    filter {
      prefix = "athena-unload/"
    }

    expiration {
      days = 1
    }
  }

  rule {
    id     = "abort-incomplete-multipart-uploads"
    status = "Enabled"

    filter {}

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}

# --- AWS Glue Data Catalog Databases -----------------------------------------------
#
# Prefixed with ${var.project}_ to avoid collisions in the account-global Glue namespace
# and allow prefix-scoped IAM ARNs (MCP is strictly limited to silver and gold).

resource "aws_glue_catalog_database" "landing" {
  name        = "${var.project}_landing"
  description = "Raw external Snappy Parquet landing tables written by src/ingestion."
}

resource "aws_glue_catalog_database" "bronze" {
  name        = "${var.project}_bronze"
  description = "Apache Iceberg bronze layer and dbt seeds managed by dbt-athena."
}

resource "aws_glue_catalog_database" "silver" {
  name        = "${var.project}_silver"
  description = "Apache Iceberg silver layer (staging and intermediate) managed by dbt-athena."
}

resource "aws_glue_catalog_database" "gold" {
  name        = "${var.project}_gold"
  description = "Apache Iceberg gold marts consumed by modeling, inference, and MCP."
}

# --- Amazon Athena Engine v3 Workgroups --------------------------------------------

resource "aws_athena_workgroup" "pipeline" {
  name          = "${var.project}-pipeline"
  description   = "Pipeline workloads: ingestion, dbt-athena, modeling UNLOAD, and CLI inference."
  force_destroy = var.allow_destroy

  configuration {
    enforce_workgroup_configuration    = true
    publish_cloudwatch_metrics_enabled = true
    bytes_scanned_cutoff_per_query     = 21474836480 # 20 GB (~$0.10/query max)

    engine_version {
      selected_engine_version = "Athena engine version 3"
    }

    result_configuration {
      output_location = "s3://${aws_s3_bucket.lake.bucket}/athena-results/pipeline/"

      encryption_configuration {
        encryption_option = "SSE_S3"
      }
    }
  }
}

resource "aws_athena_workgroup" "mcp_readonly" {
  name          = "${var.project}-mcp-readonly"
  description   = "Read-only EC2 MCP server with strict 1 GB per-query scan cap."
  force_destroy = var.allow_destroy

  configuration {
    enforce_workgroup_configuration    = true
    publish_cloudwatch_metrics_enabled = true
    bytes_scanned_cutoff_per_query     = 1073741824 # 1 GB (~$0.005/query max)

    engine_version {
      selected_engine_version = "Athena engine version 3"
    }

    result_configuration {
      output_location = "s3://${aws_s3_bucket.lake.bucket}/athena-results/mcp/"

      encryption_configuration {
        encryption_option = "SSE_S3"
      }
    }
  }
}

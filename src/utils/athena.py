"""Shared Amazon Athena (Engine v3 / Trino) client built on boto3 and pyarrow.

No ``pyathena`` or ``awswrangler``: pure ``boto3`` gives direct control over
``stop_query_execution`` on timeout and S3 prefix cleanup after ``UNLOAD``.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import boto3
import pyarrow as pa
import pyarrow.parquet as pq

from src.utils.env import load_env

logger = logging.getLogger(__name__)

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INT_TYPES = frozenset({"integer", "bigint", "smallint", "tinyint"})
_FLOAT_TYPES = frozenset({"double", "float", "real", "decimal"})
_DELETE_BATCH_SIZE = 1000
_READ_CHUNK_BYTES = 1024 * 1024
_ATHENA_MAX_PAGE_SIZE = 1000


def validate_identifier(identifier: str) -> str:
    """Guard a SQL identifier that must be interpolated into Athena DDL/DML."""
    if not identifier or not _IDENTIFIER_RE.match(identifier):
        raise ValueError(f"Invalid SQL identifier: {identifier!r}")
    return identifier


class AthenaQueryError(RuntimeError):
    """Raised when an Athena query fails, is cancelled, or times out."""

    def __init__(
        self,
        reason: str,
        query_execution_id: str | None = None,
        state: str | None = None,
    ) -> None:
        self.reason = reason
        self.query_execution_id = query_execution_id
        self.state = state
        parts = []
        if state:
            parts.append(state)
        if query_execution_id:
            parts.append(f"id={query_execution_id}")
        prefix = f"Athena query failed ({', '.join(parts)})" if parts else "Athena query failed"
        super().__init__(f"{prefix}: {reason}")


@dataclass(frozen=True)
class AthenaSettings:
    """Connection settings for an Athena workgroup."""

    region: str = "us-east-1"
    workgroup: str = "aurum-pipeline"
    staging_dir: str = ""
    catalog: str = "awsdatacatalog"
    lake_bucket: str | None = None
    timeout_s: float = 300.0
    poll_interval_s: float = 0.5

    @classmethod
    def from_env(
        cls,
        *,
        region_env: str = "AWS_REGION",
        workgroup_env: str = "AURUM_ATHENA_WORKGROUP",
        workgroup_default: str = "aurum-pipeline",
        workgroup_fallback_env: str | None = None,
        staging_dir_env: str = "AURUM_ATHENA_STAGING_DIR",
        staging_dir_fallback_env: str | None = None,
        staging_dir_subdir: str = "pipeline",
        catalog_env: str = "AURUM_GLUE_CATALOG",
        lake_bucket_env: str = "AURUM_LAKE_BUCKET",
        timeout_s: float = 300.0,
        poll_interval_s: float = 0.5,
    ) -> AthenaSettings:
        """Resolve settings from environment variables (loading repo-root ``.env`` once)."""
        load_env()

        def _env(name: str | None) -> str:
            if not name:
                return ""
            return (os.getenv(name) or "").strip()

        region = _env(region_env) or "us-east-1"
        catalog = _env(catalog_env) or "awsdatacatalog"
        lake_bucket = _env(lake_bucket_env) or None
        workgroup = _env(workgroup_env) or _env(workgroup_fallback_env) or workgroup_default
        staging_dir = _env(staging_dir_env) or _env(staging_dir_fallback_env)
        if not staging_dir and lake_bucket:
            staging_dir = f"s3://{lake_bucket}/athena-results/{staging_dir_subdir}/"

        return cls(
            region=region,
            workgroup=workgroup,
            staging_dir=staging_dir,
            catalog=catalog,
            lake_bucket=lake_bucket,
            timeout_s=timeout_s,
            poll_interval_s=poll_interval_s,
        )


def _convert_cell(value: str | None, col_type: str) -> Any:
    """Convert an Athena string datum using ``ResultSetMetadata.ColumnInfo.Type``."""
    if value is None:
        return None
    base_type = re.split(r"[\s(]", col_type.strip().lower(), maxsplit=1)[0]
    if base_type in _INT_TYPES:
        return int(value)
    if base_type in _FLOAT_TYPES:
        return float(value)
    if base_type == "boolean":
        return value.lower() == "true"
    return value


class AthenaClient:
    """Thin synchronous wrapper around boto3 Athena and S3 clients."""

    def __init__(
        self,
        settings: AthenaSettings,
        *,
        athena_client: Any | None = None,
        s3_client: Any | None = None,
    ) -> None:
        self.settings = settings
        self._athena = athena_client
        self._s3 = s3_client

    @property
    def athena(self) -> Any:
        if self._athena is None:
            self._athena = boto3.client("athena", region_name=self.settings.region)
        return self._athena

    @property
    def s3(self) -> Any:
        if self._s3 is None:
            self._s3 = boto3.client("s3", region_name=self.settings.region)
        return self._s3

    def execute_query(
        self,
        sql: str,
        database: str | None = None,
        timeout_s: float | None = None,
    ) -> str:
        """Start an Athena query, poll until completion, and cancel on timeout."""
        context: dict[str, str] = {"Catalog": self.settings.catalog}
        if database:
            context["Database"] = database

        kwargs: dict[str, Any] = {
            "QueryString": sql,
            "WorkGroup": self.settings.workgroup,
            "QueryExecutionContext": context,
        }
        if self.settings.staging_dir:
            kwargs["ResultConfiguration"] = {"OutputLocation": self.settings.staging_dir}

        response = self.athena.start_query_execution(**kwargs)
        query_id: str = response["QueryExecutionId"]

        limit = self.settings.timeout_s if timeout_s is None else timeout_s
        deadline = time.monotonic() + limit

        while True:
            status = self.athena.get_query_execution(QueryExecutionId=query_id)[
                "QueryExecution"
            ]["Status"]
            state = status["State"]
            if state == "SUCCEEDED":
                return query_id
            if state in ("FAILED", "CANCELLED"):
                reason = status.get("StateChangeReason") or f"Query {state}"
                raise AthenaQueryError(reason=reason, query_execution_id=query_id, state=state)

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                try:
                    self.athena.stop_query_execution(QueryExecutionId=query_id)
                except Exception:
                    logger.warning(
                        "Failed to stop timed-out Athena query %s", query_id, exc_info=True
                    )
                raise AthenaQueryError(
                    reason=f"Query timed out after {limit:g}s",
                    query_execution_id=query_id,
                    state="TIMEOUT",
                )

            if self.settings.poll_interval_s > 0:
                time.sleep(min(self.settings.poll_interval_s, remaining))

    def fetch_results(
        self, query_execution_id: str, max_rows: int = 1000
    ) -> dict[str, Any]:
        """Paginate Athena query results up to ``max_rows + 1`` to report exact truncation."""
        if max_rows < 0:
            raise ValueError(f"max_rows must be >= 0, got {max_rows}")

        target = max_rows + 1
        columns: list[str] = []
        col_types: list[str] = []
        rows: list[list[Any]] = []
        next_token: str | None = None
        first_page = True

        while len(rows) < target:
            remaining = target - len(rows)
            page_size = min(remaining + (1 if first_page else 0), _ATHENA_MAX_PAGE_SIZE)
            kwargs: dict[str, Any] = {
                "QueryExecutionId": query_execution_id,
                "MaxResults": page_size,
            }
            if next_token:
                kwargs["NextToken"] = next_token

            response = self.athena.get_query_results(**kwargs)
            result_set = response.get("ResultSet", {})
            if first_page:
                col_info = result_set.get("ResultSetMetadata", {}).get("ColumnInfo", [])
                columns = [c["Name"] for c in col_info]
                col_types = [c.get("Type", "varchar") for c in col_info]

            raw_rows = result_set.get("Rows", [])
            data_rows = raw_rows[1:] if (first_page and raw_rows) else raw_rows
            first_page = False

            for row in data_rows:
                data = row.get("Data", [])
                rows.append(
                    [
                        _convert_cell(
                            data[i].get("VarCharValue") if i < len(data) else None,
                            col_types[i],
                        )
                        for i in range(len(columns))
                    ]
                )
                if len(rows) >= target:
                    break

            next_token = response.get("NextToken")
            if not next_token:
                break

        truncated = len(rows) > max_rows
        kept = rows[:max_rows]
        return {
            "columns": columns,
            "rows": kept,
            "row_count": len(kept),
            "truncated": truncated,
        }

    def query_rows(
        self,
        sql: str,
        database: str | None = None,
        max_rows: int = 1000,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Execute ``sql`` and return typed rows, truncation flag, elapsed time and query id."""
        started = time.perf_counter()
        query_id = self.execute_query(sql, database=database, timeout_s=timeout_s)
        payload = self.fetch_results(query_id, max_rows=max_rows)
        elapsed_ms = round((time.perf_counter() - started) * 1000)
        return {
            **payload,
            "elapsed_ms": elapsed_ms,
            "query_execution_id": query_id,
        }

    def read_declared_types(self, schema: str, table: str) -> dict[str, str]:
        """Return ``{column_name: data_type}`` from ``information_schema.columns``."""
        safe_schema = validate_identifier(schema)
        safe_table = validate_identifier(table)
        sql = (
            "SELECT column_name, data_type "
            "FROM information_schema.columns "
            f"WHERE table_schema = '{safe_schema}' AND table_name = '{safe_table}' "
            "ORDER BY ordinal_position"
        )
        result = self.query_rows(sql, database=safe_schema, max_rows=100_000)
        rows = result["rows"]
        if not rows:
            raise ValueError(f"{safe_schema}.{safe_table} does not exist")
        return {row[0]: row[1] for row in rows}

    def _list_s3_keys(self, bucket: str, prefix: str) -> list[str]:
        keys: list[str] = []
        paginator = self.s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                if not key.endswith("/"):
                    keys.append(key)
        return keys

    def _delete_s3_keys(self, bucket: str, keys: list[str]) -> None:
        for i in range(0, len(keys), _DELETE_BATCH_SIZE):
            batch = keys[i : i + _DELETE_BATCH_SIZE]
            self.s3.delete_objects(
                Bucket=bucket,
                Delete={"Objects": [{"Key": k} for k in batch], "Quiet": True},
            )

    def _cleanup_s3_prefix(self, bucket: str, prefix: str) -> None:
        try:
            keys = self._list_s3_keys(bucket, prefix)
            if keys:
                self._delete_s3_keys(bucket, keys)
        except Exception:
            logger.warning(
                "Failed to clean up transient UNLOAD objects at s3://%s/%s",
                bucket,
                prefix,
                exc_info=True,
            )

    def unload_to_parquet(
        self,
        sql: str,
        schema: pa.Schema,
        path: Path,
        database: str | None = None,
    ) -> int:
        """Execute Athena ``UNLOAD`` to Snappy Parquet, stream into ``path``, and clean S3.

        The output lands on a scratch file and replaces ``path`` atomically only after all
        shards are written and at least one row is present. Transient objects under
        ``athena-unload/<uuid>/`` are always deleted in ``finally:``.
        """
        bucket = self.settings.lake_bucket
        if not bucket:
            raise ValueError("AURUM_LAKE_BUCKET is required for UNLOAD")

        run_id = uuid4().hex
        prefix = f"athena-unload/{run_id}/"
        destination = f"s3://{bucket}/{prefix}"
        unload_sql = (
            f"UNLOAD ({sql}) TO '{destination}' "
            "WITH (format = 'PARQUET', compression = 'SNAPPY')"
        )

        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(f"{path.suffix}.{run_id[:8]}.partial")
        rows = 0
        try:
            self.execute_query(unload_sql, database=database)
            keys = self._list_s3_keys(bucket, prefix)
            with pq.ParquetWriter(partial, schema, compression="snappy") as writer:
                for key in keys:
                    obj = self.s3.get_object(Bucket=bucket, Key=key)
                    body = obj["Body"]
                    with tempfile.TemporaryFile() as shard_file:
                        try:
                            while True:
                                chunk = body.read(_READ_CHUNK_BYTES)
                                if not chunk:
                                    break
                                shard_file.write(chunk)
                        finally:
                            close = getattr(body, "close", None)
                            if callable(close):
                                close()
                        shard_file.seek(0)
                        parquet_file = pq.ParquetFile(shard_file)
                        for batch in parquet_file.iter_batches():
                            table = pa.Table.from_batches([batch])
                            if table.num_rows == 0:
                                continue
                            table = table.select(schema.names).cast(schema)
                            writer.write_table(table)
                            rows += table.num_rows
                            logger.info("Streamed %s rows to %s", rows, path.name)
            if rows == 0:
                raise ValueError(f"{sql} returned no rows")
            partial.replace(path)
            return rows
        finally:
            partial.unlink(missing_ok=True)
            self._cleanup_s3_prefix(bucket, prefix)

"""Amazon Athena / S3 / Glue landing sink for ingestion.

Landing tables are unpartitioned Hive External Parquet (Snappy) tables registered in
Glue database ``aurum_landing`` at ``s3://<bucket>/<s3_prefix>/<table>/``.

Self-contained using only ``boto3`` and ``pyarrow`` (no ``pyathena``, no
``awswrangler``, and no dependency on ``src.utils.athena``).
"""

from __future__ import annotations

import io
import os
import re
import time
import uuid
from datetime import date
from typing import Any, Dict, List

import boto3
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from botocore.exceptions import ClientError

from src.ingestion.datasources.base_datasource import BaseDatasource
from src.ingestion.factory.registory import register_datasource
from src.utils.env import load_env

load_env()

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DELETE_BATCH_SIZE = 1000
_PARQUET_INPUT_FORMAT = "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat"
_PARQUET_OUTPUT_FORMAT = "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat"
_PARQUET_SERDE = "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe"
_MUTABLE_GLUE_TABLE_KEYS = (
    "Name",
    "Description",
    "Owner",
    "Retention",
    "PartitionKeys",
    "TableType",
    "Parameters",
)


class AthenaQueryError(RuntimeError):
    """Raised when an Athena query fails, is cancelled, or times out."""

    def __init__(self, message: str, query_execution_id: str | None = None):
        super().__init__(message)
        self.query_execution_id = query_execution_id


def normalize_column_name(name: str) -> str:
    """Normalize a DataFrame or config column name for Athena/Glue storage."""
    return re.sub(r"[^a-z0-9_]+", "_", name.strip().lower()).strip("_")


def validate_identifier(identifier: str) -> str:
    """Reject anything that cannot be interpolated as a bare SQL identifier."""
    if not identifier or not _IDENTIFIER_RE.match(identifier):
        raise ValueError(f"Invalid SQL identifier: {identifier!r}")
    return identifier


def _is_entity_not_found(error: BaseException) -> bool:
    if isinstance(error, ClientError):
        return error.response.get("Error", {}).get("Code") == "EntityNotFoundException"
    return False


def _normalize_frame_columns(data: pd.DataFrame) -> pd.DataFrame:
    """Return a shallow copy of ``data`` with normalized, collision-free column names."""
    normalized: List[str] = []
    seen: Dict[str, str] = {}
    for col in data.columns:
        raw = str(col)
        norm = normalize_column_name(raw)
        if not norm:
            raise ValueError(f"Column name {raw!r} normalizes to an empty identifier")
        validate_identifier(norm)
        if norm in seen:
            raise ValueError(
                f"Duplicate normalized column name {norm!r} from {seen[norm]!r} and {raw!r}"
            )
        seen[norm] = raw
        normalized.append(norm)

    result = data.copy(deep=False)
    result.columns = normalized
    return result


def _arrow_type_to_glue_type(arrow_type: pa.DataType) -> str:
    """Map a coerced PyArrow column type to its Glue DDL type string."""
    if pa.types.is_int64(arrow_type) or pa.types.is_int32(arrow_type):
        return "bigint"
    if pa.types.is_float64(arrow_type) or pa.types.is_float32(arrow_type):
        return "double"
    if pa.types.is_boolean(arrow_type):
        return "boolean"
    if pa.types.is_date32(arrow_type):
        return "date"
    if pa.types.is_timestamp(arrow_type):
        return "timestamp"
    if pa.types.is_string(arrow_type):
        return "string"
    if pa.types.is_integer(arrow_type):
        return "bigint"
    if pa.types.is_floating(arrow_type):
        return "double"
    if pa.types.is_date(arrow_type):
        return "date"
    if pa.types.is_large_string(arrow_type) or pa.types.is_null(arrow_type):
        return "string"
    raise ValueError(f"Unsupported PyArrow type for Glue Parquet table: {arrow_type!r}")


def _coerce_column(col: pa.ChunkedArray, field_type: pa.DataType) -> pa.ChunkedArray:
    """Coerce an Arrow column so Parquet output is safe for Glue and Athena Engine v3."""
    if pa.types.is_timestamp(field_type):
        if field_type.tz is not None:
            col = pc.cast(col, pa.timestamp("us", tz="UTC"), safe=False)
            return pc.cast(col, pa.timestamp("us"))
        if field_type.unit != "us":
            return pc.cast(col, pa.timestamp("us"), safe=False)
        return col

    if (
        pa.types.is_null(field_type)
        or pa.types.is_large_string(field_type)
        or pa.types.is_string_view(field_type)
        or pa.types.is_dictionary(field_type)
    ):
        return pc.cast(col, pa.string())

    if pa.types.is_date64(field_type):
        return pc.cast(col, pa.date32())

    if (
        pa.types.is_int8(field_type)
        or pa.types.is_int16(field_type)
        or pa.types.is_int32(field_type)
        or pa.types.is_unsigned_integer(field_type)
    ):
        return pc.cast(col, pa.int64())

    if pa.types.is_float16(field_type) or pa.types.is_float32(field_type):
        return pc.cast(col, pa.float64())

    return col


def _dataframe_to_parquet_table(data: pd.DataFrame) -> pa.Table:
    """Convert a normalized DataFrame to an Athena/Glue-safe PyArrow Table."""
    # Ensure pure object columns that contain non-date mixed values can still serialize
    # cleanly as string instead of crashing Arrow type inference.
    try:
        table = pa.Table.from_pandas(data, preserve_index=False)
    except (pa.ArrowTypeError, pa.ArrowInvalid):
        coerced_df = data.copy(deep=False)
        for col_name in coerced_df.columns:
            if pd.api.types.is_object_dtype(coerced_df[col_name]):
                coerced_df[col_name] = coerced_df[col_name].map(
                    lambda v: None if v is None or (not isinstance(v, str) and pd.isna(v)) else str(v)
                )
        table = pa.Table.from_pandas(coerced_df, preserve_index=False)

    arrays: List[pa.ChunkedArray] = []
    fields: List[pa.Field] = []
    for idx, field in enumerate(table.schema):
        col = _coerce_column(table.column(idx), field.type)
        arrays.append(col)
        fields.append(pa.field(field.name, col.type, nullable=True))

    return pa.table(arrays, schema=pa.schema(fields))


@register_datasource("athena")
class AthenaDataSource(BaseDatasource):
    """Write Snappy Parquet to S3 and query via Athena Engine v3 / AWS Glue."""

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        self._s3 = None
        self._glue = None
        self._athena = None
        self._cached_columns: List[Dict[str, str]] | None = None

    # ------------------------------------------------------------------ config

    def _region(self) -> str:
        env_name = self.config.get("region_env", "AWS_REGION")
        return os.getenv(env_name) or self.config.get("region") or "us-east-1"

    def _bucket(self) -> str:
        env_name = self.config.get("bucket_env", "AURUM_LAKE_BUCKET")
        bucket = os.getenv(env_name) or self.config.get("bucket")
        if not bucket:
            raise ValueError(
                f"AthenaDataSource requires bucket via env {env_name!r} or config 'bucket'"
            )
        return bucket

    def _staging_dir(self) -> str | None:
        env_name = self.config.get("staging_dir_env", "AURUM_ATHENA_STAGING_DIR")
        return os.getenv(env_name) or self.config.get("staging_dir")

    def _workgroup(self) -> str:
        env_name = self.config.get("workgroup_env", "AURUM_ATHENA_WORKGROUP")
        return os.getenv(env_name) or self.config.get("workgroup") or "aurum-pipeline"

    def _catalog(self) -> str:
        env_name = self.config.get("catalog_env", "AURUM_GLUE_CATALOG")
        return os.getenv(env_name) or self.config.get("catalog") or "awsdatacatalog"

    def _database(self) -> str:
        env_name = self.config.get("database_env", "AURUM_ATHENA_DB_LANDING")
        return os.getenv(env_name) or self.config.get("database") or "aurum_landing"

    def _s3_prefix(self) -> str:
        return (self.config.get("s3_prefix") or "landing").strip("/")

    def _table(self) -> str:
        table = self.config.get("table")
        if not table:
            raise ValueError("Datasource must include a table")
        return table

    def _glue_catalog_kwargs(self) -> Dict[str, str]:
        # Glue APIs reject the literal "awsdatacatalog" (they expect a 12-digit account ID
        # if CatalogId is supplied); omit it for the default account catalog.
        catalog = self._catalog()
        if catalog and catalog != "awsdatacatalog":
            return {"CatalogId": catalog}
        return {}

    def _poll_interval_s(self) -> float:
        return float(self.config.get("poll_interval_s", 0.5))

    def _timeout_s(self) -> float:
        return float(self.config.get("timeout_s", 300.0))

    # -------------------------------------------------------------- lifecycle

    def connect(self) -> None:
        """Lazily construct boto3 S3, Glue, and Athena clients."""
        region = self._region()
        if self._s3 is None:
            self._s3 = boto3.client("s3", region_name=region)
        if self._glue is None:
            self._glue = boto3.client("glue", region_name=region)
        if self._athena is None:
            self._athena = boto3.client("athena", region_name=region)

    def disconnect(self) -> None:
        """No-op cleanup to match the sink contract expected by freshness.py."""
        return None

    def read_data(
        self,
        run_date: str | None = None,
        watermarks: Dict[str, date] | None = None,
    ) -> pd.DataFrame | None:
        # Intentionally empty: AthenaDataSource is the write side of the framework.
        return None

    # ------------------------------------------------------------------- glue

    def _table_exists(self, database: str, table: str) -> bool:
        try:
            self._glue.get_table(
                DatabaseName=database,
                Name=table,
                **self._glue_catalog_kwargs(),
            )
            return True
        except ClientError as error:
            if _is_entity_not_found(error):
                return False
            raise

    def _schema_to_glue_columns(self, schema: pa.Schema) -> List[Dict[str, str]]:
        return [
            {"Name": field.name, "Type": _arrow_type_to_glue_type(field.type)}
            for field in schema
        ]

    def _build_storage_descriptor(
        self,
        location: str,
        columns: List[Dict[str, str]],
        existing_sd: Dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        if existing_sd is not None:
            sd = dict(existing_sd)
            sd["Columns"] = columns
            return sd
        return {
            "Columns": columns,
            "Location": location,
            "InputFormat": _PARQUET_INPUT_FORMAT,
            "OutputFormat": _PARQUET_OUTPUT_FORMAT,
            "SerdeInfo": {"SerializationLibrary": _PARQUET_SERDE},
        }

    def _ensure_glue_table(self, database: str, table: str, bucket: str, schema: pa.Schema) -> None:
        incoming_columns = self._schema_to_glue_columns(schema)
        if self._cached_columns is not None:
            known_names = {col["Name"] for col in self._cached_columns}
            if all(col["Name"] in known_names for col in incoming_columns):
                return

        catalog_kwargs = self._glue_catalog_kwargs()
        location = f"s3://{bucket}/{self._s3_prefix()}/{table}/"

        try:
            response = self._glue.get_table(
                DatabaseName=database,
                Name=table,
                **catalog_kwargs,
            )
        except ClientError as error:
            if not _is_entity_not_found(error):
                raise
            table_input = {
                "Name": table,
                "TableType": "EXTERNAL_TABLE",
                "Parameters": {"classification": "parquet", "EXTERNAL": "TRUE"},
                "StorageDescriptor": self._build_storage_descriptor(location, incoming_columns),
            }
            self._glue.create_table(
                DatabaseName=database,
                TableInput=table_input,
                **catalog_kwargs,
            )
            self._cached_columns = list(incoming_columns)
            self.logger.info("Created Glue EXTERNAL_TABLE %s.%s at %s", database, table, location)
            return

        existing_table = response.get("Table") or {}
        existing_sd = existing_table.get("StorageDescriptor") or {}
        existing_columns = list(existing_sd.get("Columns") or [])
        existing_names = {col["Name"] for col in existing_columns}
        new_columns = [col for col in incoming_columns if col["Name"] not in existing_names]

        if new_columns:
            merged_columns = existing_columns + new_columns
            table_input = {
                key: existing_table[key]
                for key in _MUTABLE_GLUE_TABLE_KEYS
                if key in existing_table
            }
            table_input.setdefault("Name", table)
            table_input["StorageDescriptor"] = self._build_storage_descriptor(
                location, merged_columns, existing_sd=existing_sd
            )
            self._glue.update_table(
                DatabaseName=database,
                TableInput=table_input,
                **catalog_kwargs,
            )
            self._cached_columns = merged_columns
            self.logger.info(
                "Evolved Glue table %s.%s with new columns: %s",
                database,
                table,
                [col["Name"] for col in new_columns],
            )
        else:
            self._cached_columns = existing_columns

    # ------------------------------------------------------------------ write

    def write_data(self, run_date: str, data: pd.DataFrame) -> None:
        """Write ``data`` as Snappy Parquet to S3 and ensure its Glue table exists."""
        if data is None or data.empty:
            self.logger.info("Skipping empty write for %s", run_date)
            return

        database = validate_identifier(self._database())
        table = validate_identifier(self._table())
        bucket = self._bucket()

        normalized = _normalize_frame_columns(data)
        arrow_table = _dataframe_to_parquet_table(normalized)

        buf = io.BytesIO()
        pq.write_table(arrow_table, buf, compression="snappy")

        key = f"{self._s3_prefix()}/{table}/{run_date}_{uuid.uuid4().hex}.parquet"
        self.connect()
        self.logger.info(
            "Writing %d rows to s3://%s/%s", len(normalized), bucket, key
        )
        self._s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=buf.getvalue(),
            ContentType="application/octet-stream",
        )
        self._ensure_glue_table(database, table, bucket, arrow_table.schema)

    # ----------------------------------------------------------------- athena

    def _execute_query(self, sql: str, database: str) -> str:
        kwargs: Dict[str, Any] = {
            "QueryString": sql,
            "QueryExecutionContext": {
                "Database": database,
                "Catalog": self._catalog(),
            },
            "WorkGroup": self._workgroup(),
        }
        staging_dir = self._staging_dir()
        if staging_dir:
            kwargs["ResultConfiguration"] = {"OutputLocation": staging_dir}

        start_response = self._athena.start_query_execution(**kwargs)
        query_execution_id = start_response["QueryExecutionId"]

        deadline = time.monotonic() + self._timeout_s()
        poll_interval = self._poll_interval_s()

        while True:
            execution = self._athena.get_query_execution(
                QueryExecutionId=query_execution_id
            )["QueryExecution"]
            status = execution["Status"]
            state = status["State"]

            if state == "SUCCEEDED":
                return query_execution_id
            if state in ("FAILED", "CANCELLED"):
                reason = status.get("StateChangeReason", "unknown error")
                raise AthenaQueryError(
                    f"Athena query {query_execution_id} {state}: {reason}",
                    query_execution_id=query_execution_id,
                )

            if time.monotonic() >= deadline:
                try:
                    self._athena.stop_query_execution(QueryExecutionId=query_execution_id)
                except Exception:
                    self.logger.warning(
                        "Failed to stop timed-out Athena query %s", query_execution_id
                    )
                raise AthenaQueryError(
                    f"Athena query {query_execution_id} timed out after {self._timeout_s()}s",
                    query_execution_id=query_execution_id,
                )

            time.sleep(poll_interval)

    def _fetch_rows(self, query_execution_id: str) -> List[List[str | None]]:
        rows: List[List[str | None]] = []
        next_token: str | None = None
        first_page = True

        while True:
            kwargs: Dict[str, Any] = {"QueryExecutionId": query_execution_id}
            if next_token:
                kwargs["NextToken"] = next_token

            response = self._athena.get_query_results(**kwargs)
            page_rows = response.get("ResultSet", {}).get("Rows", [])
            if first_page:
                page_rows = page_rows[1:]  # skip header row
                first_page = False

            for row in page_rows:
                rows.append([cell.get("VarCharValue") for cell in row.get("Data", [])])

            next_token = response.get("NextToken")
            if not next_token:
                break

        return rows

    # ------------------------------------------------------------- watermarks

    def get_watermarks(
        self, group_by: str = "symbol", date_column: str = "date"
    ) -> Dict[str, date]:
        """Return the latest stored date for each value in ``group_by``."""
        table = self.config.get("table")
        if not table:
            raise ValueError("Datasource must include a table for watermark lookup")

        database = validate_identifier(self._database())
        table = validate_identifier(table)
        norm_group_by = validate_identifier(normalize_column_name(group_by))
        norm_date_column = validate_identifier(normalize_column_name(date_column))

        self.connect()
        if not self._table_exists(database, table):
            self.logger.info("Watermark table %s.%s does not exist yet", database, table)
            return {}

        sql = (
            f'SELECT "{norm_group_by}" AS group_key, '
            f'MAX("{norm_date_column}") AS max_date '
            f'FROM "{database}"."{table}" '
            f'GROUP BY "{norm_group_by}"'
        )
        query_execution_id = self._execute_query(sql, database)
        rows = self._fetch_rows(query_execution_id)
        if not rows:
            return {}

        watermarks: Dict[str, date] = {}
        for row in rows:
            if len(row) < 2:
                continue
            group_key, max_date = row[0], row[1]
            if group_key is None or max_date is None:
                continue
            watermarks[group_key] = pd.Timestamp(max_date).date()
        return watermarks

    def get_max_value(self, column: str):
        """Return ``MAX(column)`` from the configured table, or ``None``."""
        table = self.config.get("table")
        if not table:
            raise ValueError("Datasource must include a table for max-value lookup")

        database = validate_identifier(self._database())
        table = validate_identifier(table)
        norm_column = validate_identifier(normalize_column_name(column))

        self.connect()
        if not self._table_exists(database, table):
            self.logger.info("Table %s.%s does not exist yet", database, table)
            return None

        sql = f'SELECT MAX("{norm_column}") AS max_value FROM "{database}"."{table}"'
        query_execution_id = self._execute_query(sql, database)
        rows = self._fetch_rows(query_execution_id)
        if not rows or not rows[0]:
            return None

        return rows[0][0]

    # --------------------------------------------------------------- truncate

    def truncate(self) -> str:
        """Delete all S3 objects under the table prefix while keeping Glue metadata."""
        database = validate_identifier(self._database())
        table = validate_identifier(self._table())
        bucket = self._bucket()
        prefix = f"{self._s3_prefix()}/{table}/"

        self.connect()
        keys: List[Dict[str, str]] = []
        continuation_token: str | None = None

        while True:
            kwargs: Dict[str, Any] = {"Bucket": bucket, "Prefix": prefix}
            if continuation_token:
                kwargs["ContinuationToken"] = continuation_token
            response = self._s3.list_objects_v2(**kwargs)
            for obj in response.get("Contents", []):
                keys.append({"Key": obj["Key"]})
            if not response.get("IsTruncated"):
                break
            continuation_token = response.get("NextContinuationToken")

        deleted_count = 0
        for start in range(0, len(keys), _DELETE_BATCH_SIZE):
            batch = keys[start : start + _DELETE_BATCH_SIZE]
            delete_response = self._s3.delete_objects(
                Bucket=bucket,
                Delete={"Objects": batch, "Quiet": True},
            )
            errors = delete_response.get("Errors") or []
            if errors:
                raise RuntimeError(
                    f"Failed to delete S3 objects under s3://{bucket}/{prefix}: {errors}"
                )
            deleted_count += len(batch)

        qualified = f"{database}.{table}"
        self.logger.info(
            "Truncated %s (%d objects deleted under s3://%s/%s)",
            qualified,
            deleted_count,
            bucket,
            prefix,
        )
        return qualified

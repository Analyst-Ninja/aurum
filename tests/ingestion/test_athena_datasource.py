"""Unit tests for ``AthenaDataSource`` with fully mocked S3, Glue, and Athena clients."""

from __future__ import annotations

import io
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from botocore.exceptions import ClientError

from src.ingestion.datasources.storage import athena
from src.ingestion.factory import factory
from src.ingestion.factory.registory import DATASOURCE_REGISTRY
from src.utils.config_reader import read_config


def _entity_not_found() -> ClientError:
    return ClientError(
        {
            "Error": {
                "Code": "EntityNotFoundException",
                "Message": "Table not found",
            }
        },
        "GetTable",
    )


def _access_denied() -> ClientError:
    return ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "denied"}},
        "GetTable",
    )


class _FakeS3:
    def __init__(self, pages: List[Dict[str, Any]] | None = None, delete_errors: List[Dict[str, Any]] | None = None):
        self.puts: List[Dict[str, Any]] = []
        self.list_calls: List[Dict[str, Any]] = []
        self.delete_calls: List[Dict[str, Any]] = []
        self._pages = list(pages or [])
        self._delete_errors = delete_errors or []

    def put_object(self, **kwargs):
        self.puts.append(kwargs)
        return {"ETag": '"abc"'}

    def list_objects_v2(self, **kwargs):
        self.list_calls.append(kwargs)
        if not self._pages:
            return {"IsTruncated": False}
        return self._pages.pop(0)

    def delete_objects(self, **kwargs):
        self.delete_calls.append(kwargs)
        if self._delete_errors:
            return {"Errors": self._delete_errors}
        return {"Deleted": kwargs["Delete"]["Objects"]}


class _FakeGlue:
    def __init__(self, table: Dict[str, Any] | None = None, get_error: ClientError | None = None):
        self.table = table
        self.get_error = get_error
        self.get_calls: List[Dict[str, Any]] = []
        self.create_calls: List[Dict[str, Any]] = []
        self.update_calls: List[Dict[str, Any]] = []

    def get_table(self, **kwargs):
        self.get_calls.append(kwargs)
        if self.get_error is not None:
            raise self.get_error
        if self.table is None:
            raise _entity_not_found()
        return {"Table": self.table}

    def create_table(self, **kwargs):
        self.create_calls.append(kwargs)
        self.table = dict(kwargs["TableInput"])
        return {}

    def update_table(self, **kwargs):
        self.update_calls.append(kwargs)
        self.table = dict(kwargs["TableInput"])
        return {}


class _FakeAthena:
    def __init__(
        self,
        states: List[str] | None = None,
        result_pages: List[Dict[str, Any]] | None = None,
        reason: str = "boom",
    ):
        self.start_calls: List[Dict[str, Any]] = []
        self.get_exec_calls: List[str] = []
        self.stop_calls: List[str] = []
        self.result_calls: List[Dict[str, Any]] = []
        self._states = list(states or ["SUCCEEDED"])
        self._result_pages = list(result_pages or [{"ResultSet": {"Rows": []}}])
        self._reason = reason

    def start_query_execution(self, **kwargs):
        self.start_calls.append(kwargs)
        return {"QueryExecutionId": "qid-123"}

    def get_query_execution(self, QueryExecutionId: str):
        self.get_exec_calls.append(QueryExecutionId)
        state = self._states.pop(0) if len(self._states) > 1 else self._states[0]
        status: Dict[str, Any] = {"State": state}
        if state in ("FAILED", "CANCELLED"):
            status["StateChangeReason"] = self._reason
        return {"QueryExecution": {"Status": status}}

    def stop_query_execution(self, QueryExecutionId: str):
        self.stop_calls.append(QueryExecutionId)
        return {}

    def get_query_results(self, **kwargs):
        self.result_calls.append(kwargs)
        return self._result_pages.pop(0)


def _make_source(
    s3=None,
    glue=None,
    athena_client=None,
    **overrides,
) -> athena.AthenaDataSource:
    config: Dict[str, Any] = {
        "type": "athena",
        "name": "ohlcv_1d_sink",
        "bucket": "aurum-lake-test",
        "staging_dir": "s3://aurum-lake-test/athena-results/pipeline/",
        "workgroup": "aurum-pipeline",
        "catalog": "awsdatacatalog",
        "database": "aurum_landing",
        "s3_prefix": "landing",
        "table": "ohlcv_1d",
        "poll_interval_s": 0.0,
    }
    config.update(overrides)
    ds = athena.AthenaDataSource(config)
    ds._s3 = s3 if s3 is not None else _FakeS3()
    ds._glue = glue if glue is not None else _FakeGlue()
    ds._athena = athena_client if athena_client is not None else _FakeAthena()
    return ds


# ----------------------------------------------------------------- registration


def test_registered_in_datasource_registry():
    assert DATASOURCE_REGISTRY["athena"] is athena.AthenaDataSource
    ds = factory.create_datasource({"type": "athena", "table": "ohlcv_1d"})
    assert isinstance(ds, athena.AthenaDataSource)


# ---------------------------------------------------------------- normalization


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("ADJ CLOSE", "adj_close"),
        ("STOCK SPLITS", "stock_splits"),
        ("RUN_DATE", "run_date"),
        ("EXECUTION_ID", "execution_id"),
        ("MD5_HASH", "md5_hash"),
        ("SYMBOL", "symbol"),
        ("DATE", "date"),
        ("QTR", "qtr"),
        ("FY", "fy"),
        ("  Cash & Equivalents  ", "cash_equivalents"),
    ],
)
def test_normalize_column_name(raw, expected):
    assert athena.normalize_column_name(raw) == expected


@pytest.mark.parametrize("identifier", ["", "1abc", "a; drop table x", "a-b", "a.b", "a b"])
def test_validate_identifier_rejects_unsafe_names(identifier):
    with pytest.raises(ValueError, match="Invalid SQL identifier"):
        athena.validate_identifier(identifier)


# ------------------------------------------------------------------- write_data


def test_write_data_empty_frame_is_no_op():
    s3 = _FakeS3()
    glue = _FakeGlue()
    ds = _make_source(s3=s3, glue=glue)

    ds.write_data("2026-09-01", pd.DataFrame())

    assert s3.puts == []
    assert glue.get_calls == []
    assert glue.create_calls == []


def test_write_data_normalizes_coerces_uploads_and_creates_glue_table():
    s3 = _FakeS3()
    glue = _FakeGlue()
    ds = _make_source(s3=s3, glue=glue)

    df = pd.DataFrame(
        {
            "SYMBOL": ["AAPL"],
            "DATE": [date(2026, 9, 1)],
            "ADJ CLOSE": [225.5],
            "VOLUME": pd.Series([1000], dtype="int32"),
            "IS_ACTIVE": [True],
            "DATETIME": pd.to_datetime(["2026-09-01 09:30:00"]).tz_localize("America/New_York"),
            "EMPTY_COL": [None],
            "RUN_DATE": ["2026-09-01"],
        }
    )
    original_columns = list(df.columns)

    ds.write_data("2026-09-01", df)

    # Caller's DataFrame must not be mutated.
    assert list(df.columns) == original_columns

    # S3 object uploaded as Snappy Parquet under landing/<table>/<run_date>_<uuid>.parquet.
    assert len(s3.puts) == 1
    put = s3.puts[0]
    assert put["Bucket"] == "aurum-lake-test"
    assert put["Key"].startswith("landing/ohlcv_1d/2026-09-01_")
    assert put["Key"].endswith(".parquet")

    parquet_file = pq.ParquetFile(io.BytesIO(put["Body"]))
    assert parquet_file.metadata.row_group(0).column(0).compression == "SNAPPY"
    table = parquet_file.read()
    assert table.column_names == [
        "symbol",
        "date",
        "adj_close",
        "volume",
        "is_active",
        "datetime",
        "empty_col",
        "run_date",
    ]
    assert table.schema.field("symbol").type == pa.string()
    assert table.schema.field("date").type == pa.date32()
    assert table.schema.field("adj_close").type == pa.float64()
    assert table.schema.field("volume").type == pa.int64()
    assert table.schema.field("is_active").type == pa.bool_()
    assert table.schema.field("datetime").type == pa.timestamp("us")
    assert table.schema.field("datetime").type.tz is None
    # 09:30 EDT (UTC-4) on 2026-09-01 -> 13:30 UTC naive.
    assert table.column("datetime").to_pylist() == [datetime(2026, 9, 1, 13, 30)]
    assert table.schema.field("empty_col").type == pa.string()

    # Glue EXTERNAL_TABLE created once with expected SerDe and omitted CatalogId for default.
    assert len(glue.get_calls) == 1
    assert "CatalogId" not in glue.get_calls[0]
    assert len(glue.create_calls) == 1
    create_call = glue.create_calls[0]
    assert create_call["DatabaseName"] == "aurum_landing"
    table_input = create_call["TableInput"]
    assert table_input["Name"] == "ohlcv_1d"
    assert table_input["TableType"] == "EXTERNAL_TABLE"
    assert table_input["Parameters"] == {"classification": "parquet", "EXTERNAL": "TRUE"}
    sd = table_input["StorageDescriptor"]
    assert sd["Location"] == "s3://aurum-lake-test/landing/ohlcv_1d/"
    assert sd["InputFormat"] == "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat"
    assert sd["OutputFormat"] == "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat"
    assert (
        sd["SerdeInfo"]["SerializationLibrary"]
        == "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe"
    )
    assert sd["Columns"] == [
        {"Name": "symbol", "Type": "string"},
        {"Name": "date", "Type": "date"},
        {"Name": "adj_close", "Type": "double"},
        {"Name": "volume", "Type": "bigint"},
        {"Name": "is_active", "Type": "boolean"},
        {"Name": "datetime", "Type": "timestamp"},
        {"Name": "empty_col", "Type": "string"},
        {"Name": "run_date", "Type": "string"},
    ]

    # Second write with the same schema hits the instance cache (no extra Glue call).
    ds.write_data("2026-09-02", df)
    assert len(s3.puts) == 2
    assert len(glue.get_calls) == 1
    assert len(glue.create_calls) == 1
    assert len(glue.update_calls) == 0


def test_write_data_coerces_ns_timestamps_to_us():
    s3 = _FakeS3()
    ds = _make_source(s3=s3)

    ts_ns = pa.array([datetime(2026, 1, 2, 15, 4, 5, tzinfo=timezone.utc)], type=pa.timestamp("ns", tz="UTC"))
    df = pd.DataFrame({"TS": pd.Series(ts_ns)})

    ds.write_data("2026-01-02", df)
    table = pq.read_table(io.BytesIO(s3.puts[0]["Body"]))
    assert table.schema.field("ts").type == pa.timestamp("us")
    assert table.column("ts").to_pylist() == [datetime(2026, 1, 2, 15, 4, 5)]


def test_write_data_rejects_duplicate_normalized_columns():
    s3 = _FakeS3()
    ds = _make_source(s3=s3)

    df = pd.DataFrame({"Adj Close": [1.0], "ADJ_CLOSE": [2.0]})

    with pytest.raises(ValueError, match="Duplicate normalized column name 'adj_close'"):
        ds.write_data("2026-09-01", df)

    assert s3.puts == []


def test_write_data_evolves_glue_schema_additively():
    existing_table = {
        "Name": "ohlcv_1d",
        "DatabaseName": "aurum_landing",  # read-only metadata; must be stripped on update
        "CreateTime": "2026-01-01",
        "TableType": "EXTERNAL_TABLE",
        "Parameters": {"classification": "parquet", "EXTERNAL": "TRUE"},
        "StorageDescriptor": {
            "Columns": [{"Name": "symbol", "Type": "string"}],
            "Location": "s3://aurum-lake-test/landing/ohlcv_1d/",
            "InputFormat": athena._PARQUET_INPUT_FORMAT,
            "OutputFormat": athena._PARQUET_OUTPUT_FORMAT,
            "SerdeInfo": {"SerializationLibrary": athena._PARQUET_SERDE},
        },
    }
    glue = _FakeGlue(table=existing_table)
    ds = _make_source(glue=glue)

    df = pd.DataFrame({"SYMBOL": ["AAPL"], "STOCK SPLITS": [0.0]})
    ds.write_data("2026-09-01", df)

    assert len(glue.create_calls) == 0
    assert len(glue.update_calls) == 1
    table_input = glue.update_calls[0]["TableInput"]
    assert "DatabaseName" not in table_input
    assert "CreateTime" not in table_input
    assert table_input["StorageDescriptor"]["Columns"] == [
        {"Name": "symbol", "Type": "string"},
        {"Name": "stock_splits", "Type": "double"},
    ]


# --------------------------------------------------------------- get_watermarks


def test_get_watermarks_returns_empty_when_table_missing():
    athena_client = _FakeAthena()
    ds = _make_source(glue=_FakeGlue(), athena_client=athena_client)

    assert ds.get_watermarks("SYMBOL", "DATE") == {}
    assert athena_client.start_calls == []


def test_get_watermarks_propagates_non_missing_glue_error():
    ds = _make_source(glue=_FakeGlue(get_error=_access_denied()))

    with pytest.raises(ClientError):
        ds.get_watermarks("SYMBOL", "DATE")


def test_get_watermarks_normalizes_columns_and_paginates():
    pages = [
        {
            "ResultSet": {
                "Rows": [
                    {"Data": [{"VarCharValue": "group_key"}, {"VarCharValue": "max_date"}]},
                    {"Data": [{"VarCharValue": "AAPL"}, {"VarCharValue": "2026-09-04"}]},
                    {"Data": [{}, {"VarCharValue": "2026-09-04"}]},
                ]
            },
            "NextToken": "page-2",
        },
        {
            "ResultSet": {
                "Rows": [
                    {"Data": [{"VarCharValue": "MSFT"}, {"VarCharValue": "2026-09-05"}]},
                    {"Data": [{"VarCharValue": "GOOG"}, {}]},
                ]
            }
        },
    ]
    glue = _FakeGlue(table={"Name": "ohlcv_1d"})
    athena_client = _FakeAthena(states=["QUEUED", "RUNNING", "SUCCEEDED"], result_pages=pages)
    ds = _make_source(glue=glue, athena_client=athena_client)

    result = ds.get_watermarks(group_by="SYMBOL", date_column="DATE")

    assert result == {"AAPL": date(2026, 9, 4), "MSFT": date(2026, 9, 5)}
    sql = athena_client.start_calls[0]["QueryString"]
    assert 'SELECT "symbol" AS group_key, MAX("date") AS max_date' in sql
    assert 'FROM "aurum_landing"."ohlcv_1d"' in sql
    assert 'GROUP BY "symbol"' in sql
    assert athena_client.start_calls[0]["WorkGroup"] == "aurum-pipeline"
    assert athena_client.result_calls[1]["NextToken"] == "page-2"


def test_get_watermarks_returns_empty_for_empty_table():
    pages = [
        {
            "ResultSet": {
                "Rows": [
                    {"Data": [{"VarCharValue": "group_key"}, {"VarCharValue": "max_date"}]},
                ]
            }
        }
    ]
    ds = _make_source(glue=_FakeGlue(table={"Name": "ohlcv_1d"}), athena_client=_FakeAthena(result_pages=pages))

    assert ds.get_watermarks() == {}


# ---------------------------------------------------------------- get_max_value


def test_get_max_value_returns_none_when_table_missing():
    athena_client = _FakeAthena()
    ds = _make_source(glue=_FakeGlue(), athena_client=athena_client)

    assert ds.get_max_value("RUN_DATE") is None
    assert athena_client.start_calls == []


def test_get_max_value_normalizes_column_and_returns_scalar():
    pages = [
        {
            "ResultSet": {
                "Rows": [
                    {"Data": [{"VarCharValue": "max_value"}]},
                    {"Data": [{"VarCharValue": "2026-09-01"}]},
                ]
            }
        }
    ]
    athena_client = _FakeAthena(result_pages=pages)
    ds = _make_source(glue=_FakeGlue(table={"Name": "ohlcv_1d"}), athena_client=athena_client)

    assert ds.get_max_value("RUN_DATE") == "2026-09-01"
    assert (
        athena_client.start_calls[0]["QueryString"]
        == 'SELECT MAX("run_date") AS max_value FROM "aurum_landing"."ohlcv_1d"'
    )


def test_get_max_value_returns_none_on_null_or_empty():
    pages = [
        {
            "ResultSet": {
                "Rows": [
                    {"Data": [{"VarCharValue": "max_value"}]},
                    {"Data": [{}]},
                ]
            }
        }
    ]
    ds = _make_source(glue=_FakeGlue(table={"Name": "ohlcv_1d"}), athena_client=_FakeAthena(result_pages=pages))

    assert ds.get_max_value("RUN_DATE") is None


def test_failed_athena_query_raises():
    athena_client = _FakeAthena(states=["FAILED"], reason="SYNTAX_ERROR")
    ds = _make_source(glue=_FakeGlue(table={"Name": "ohlcv_1d"}), athena_client=athena_client)

    with pytest.raises(athena.AthenaQueryError, match="SYNTAX_ERROR"):
        ds.get_max_value("RUN_DATE")


# --------------------------------------------------------------------- truncate


def test_truncate_deletes_in_batches_of_1000_and_preserves_glue_metadata():
    page_1 = {
        "Contents": [{"Key": f"landing/ohlcv_1d/f_{i}.parquet"} for i in range(1000)],
        "IsTruncated": True,
        "NextContinuationToken": "tok-1",
    }
    page_2 = {
        "Contents": [{"Key": f"landing/ohlcv_1d/f_{i}.parquet"} for i in range(1000, 1250)],
        "IsTruncated": False,
    }
    s3 = _FakeS3(pages=[page_1, page_2])
    glue = _FakeGlue(table={"Name": "ohlcv_1d"})
    ds = _make_source(s3=s3, glue=glue)

    qualified = ds.truncate()

    assert qualified == "aurum_landing.ohlcv_1d"
    assert len(s3.list_calls) == 2
    assert s3.list_calls[0]["Prefix"] == "landing/ohlcv_1d/"
    assert s3.list_calls[1]["ContinuationToken"] == "tok-1"
    assert [len(call["Delete"]["Objects"]) for call in s3.delete_calls] == [1000, 250]
    assert glue.get_calls == []
    assert glue.create_calls == []
    assert glue.update_calls == []


def test_truncate_empty_prefix_is_no_op():
    s3 = _FakeS3(pages=[{"IsTruncated": False}])
    ds = _make_source(s3=s3)

    assert ds.truncate() == "aurum_landing.ohlcv_1d"
    assert s3.delete_calls == []


def test_truncate_raises_on_s3_delete_errors():
    s3 = _FakeS3(
        pages=[{"Contents": [{"Key": "landing/ohlcv_1d/a.parquet"}], "IsTruncated": False}],
        delete_errors=[{"Key": "landing/ohlcv_1d/a.parquet", "Code": "AccessDenied"}],
    )
    ds = _make_source(s3=s3)

    with pytest.raises(RuntimeError, match="Failed to delete S3 objects"):
        ds.truncate()


# ------------------------------------------------------------ lifecycle & yaml


def test_connect_builds_lazy_boto3_clients(monkeypatch):
    created = []

    def _fake_client(service_name, region_name=None):
        created.append((service_name, region_name))
        return object()

    monkeypatch.setattr(athena.boto3, "client", _fake_client)
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    ds = athena.AthenaDataSource({"type": "athena", "table": "ohlcv_1d"})

    ds.connect()
    ds.connect()  # idempotent
    ds.disconnect()  # no-op

    assert created == [("s3", "us-east-1"), ("glue", "us-east-1"), ("athena", "us-east-1")]
    assert ds.read_data() is None


def test_all_eight_feed_configs_target_athena():
    config_paths = sorted(Path("src/ingestion/configs").rglob("*.yaml"))
    assert len(config_paths) == 8

    for path in config_paths:
        cfg = read_config(path)
        out = cfg["output_datasource"]
        assert out["type"] == "athena", path
        assert out["region_env"] == "AWS_REGION", path
        assert out["bucket_env"] == "AURUM_LAKE_BUCKET", path
        assert out["staging_dir_env"] == "AURUM_ATHENA_STAGING_DIR", path
        assert out["workgroup_env"] == "AURUM_ATHENA_WORKGROUP", path
        assert out["catalog_env"] == "AURUM_GLUE_CATALOG", path
        assert out["database_env"] == "AURUM_ATHENA_DB_LANDING", path
        assert out["database"] == "aurum_landing", path
        assert out["s3_prefix"] == "landing", path
        assert out["primary_key"] == "MD5_HASH", path
        assert out["cols_for_pk"], path

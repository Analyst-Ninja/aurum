"""Unit tests for the shared boto3/pyarrow Athena client (zero live AWS calls)."""

from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from src.utils.athena import (
    AthenaClient,
    AthenaQueryError,
    AthenaSettings,
    validate_identifier,
)


def _parquet_bytes(table: pa.Table) -> bytes:
    buf = io.BytesIO()
    pq.write_table(table, buf, compression="snappy")
    return buf.getvalue()


class _FakeBody:
    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def close(self) -> None:
        self.closed = True


class _FakeS3:
    def __init__(self, objects: dict[str, bytes] | None = None) -> None:
        self.objects: dict[str, bytes] = dict(objects or {})
        self.deleted_batches: list[list[str]] = []
        self.fail_delete = False

    def get_paginator(self, name: str):
        assert name == "list_objects_v2"
        s3 = self

        class _Paginator:
            def paginate(self, Bucket, Prefix):  # noqa: N803
                keys = sorted(k for k in s3.objects if k.startswith(Prefix))
                yield {"Contents": [{"Key": k} for k in keys]} if keys else {}

        return _Paginator()

    def get_object(self, Bucket, Key):  # noqa: N803
        return {"Body": _FakeBody(self.objects[Key])}

    def delete_objects(self, Bucket, Delete):  # noqa: N803
        if self.fail_delete:
            raise RuntimeError("delete failed")
        keys = [item["Key"] for item in Delete["Objects"]]
        self.deleted_batches.append(keys)
        for key in keys:
            self.objects.pop(key, None)
        return {"Deleted": [{"Key": k} for k in keys]}


class _FakeAthena:
    def __init__(
        self,
        states: list[tuple[str, str | None]] | None = None,
        pages: list[dict] | None = None,
        query_id: str = "qid-123",
        on_start=None,
    ) -> None:
        self.states = list(states or [("SUCCEEDED", None)])
        self.pages = list(pages or [])
        self.query_id = query_id
        self.on_start = on_start
        self.started: list[dict] = []
        self.stopped: list[str] = []
        self.result_calls: list[dict] = []

    def start_query_execution(self, **kwargs):
        self.started.append(kwargs)
        if self.on_start is not None:
            self.on_start(kwargs)
        return {"QueryExecutionId": self.query_id}

    def get_query_execution(self, QueryExecutionId):  # noqa: N803
        state, reason = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        status = {"State": state}
        if reason is not None:
            status["StateChangeReason"] = reason
        return {"QueryExecution": {"Status": status}}

    def stop_query_execution(self, QueryExecutionId):  # noqa: N803
        self.stopped.append(QueryExecutionId)
        return {}

    def get_query_results(self, **kwargs):
        self.result_calls.append(kwargs)
        token = kwargs.get("NextToken")
        index = int(token) if token is not None else 0
        return self.pages[index]


def test_validate_identifier():
    assert validate_identifier("aurum_gold") == "aurum_gold"
    assert validate_identifier("_tmp_1") == "_tmp_1"
    for bad in ("", "1abc", "a-b", "a; DROP TABLE x", 'a"b', "a b", "aurum.gold"):
        with pytest.raises(ValueError, match="Invalid SQL identifier"):
            validate_identifier(bad)


def test_settings_from_env_defaults_and_fallbacks(monkeypatch):
    for var in (
        "AWS_REGION",
        "AURUM_LAKE_BUCKET",
        "AURUM_GLUE_CATALOG",
        "AURUM_ATHENA_WORKGROUP",
        "AURUM_ATHENA_STAGING_DIR",
        "AURUM_MCP_WORKGROUP",
        "AURUM_MCP_STAGING_DIR",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("src.utils.athena.load_env", lambda: None)

    settings = AthenaSettings.from_env(
        workgroup_env="AURUM_MCP_WORKGROUP",
        workgroup_default="aurum-mcp-readonly",
        workgroup_fallback_env="AURUM_ATHENA_WORKGROUP",
        staging_dir_env="AURUM_MCP_STAGING_DIR",
        staging_dir_fallback_env="AURUM_ATHENA_STAGING_DIR",
        staging_dir_subdir="mcp",
    )
    assert settings.region == "us-east-1"
    assert settings.catalog == "awsdatacatalog"
    assert settings.workgroup == "aurum-mcp-readonly"
    assert settings.staging_dir == ""
    assert settings.lake_bucket is None

    monkeypatch.setenv("AURUM_LAKE_BUCKET", "aurum-lake-123")
    monkeypatch.setenv("AURUM_ATHENA_WORKGROUP", "aurum-pipeline")
    derived = AthenaSettings.from_env(
        workgroup_env="AURUM_MCP_WORKGROUP",
        workgroup_default="aurum-mcp-readonly",
        workgroup_fallback_env="AURUM_ATHENA_WORKGROUP",
        staging_dir_env="AURUM_MCP_STAGING_DIR",
        staging_dir_fallback_env="AURUM_ATHENA_STAGING_DIR",
        staging_dir_subdir="mcp",
    )
    assert derived.workgroup == "aurum-pipeline"
    assert derived.staging_dir == "s3://aurum-lake-123/athena-results/mcp/"

    monkeypatch.setenv("AURUM_MCP_WORKGROUP", "aurum-mcp-readonly")
    monkeypatch.setenv("AURUM_MCP_STAGING_DIR", "s3://custom/mcp/")
    explicit = AthenaSettings.from_env(
        workgroup_env="AURUM_MCP_WORKGROUP",
        workgroup_default="aurum-mcp-readonly",
        workgroup_fallback_env="AURUM_ATHENA_WORKGROUP",
        staging_dir_env="AURUM_MCP_STAGING_DIR",
        staging_dir_fallback_env="AURUM_ATHENA_STAGING_DIR",
        staging_dir_subdir="mcp",
    )
    assert explicit.workgroup == "aurum-mcp-readonly"
    assert explicit.staging_dir == "s3://custom/mcp/"


def test_execute_query_succeeds_and_passes_context():
    athena = _FakeAthena(states=[("QUEUED", None), ("RUNNING", None), ("SUCCEEDED", None)])
    settings = AthenaSettings(
        region="us-east-1",
        workgroup="aurum-pipeline",
        staging_dir="s3://bucket/athena-results/pipeline/",
        catalog="awsdatacatalog",
        poll_interval_s=0.0,
    )
    client = AthenaClient(settings, athena_client=athena, s3_client=_FakeS3())

    qid = client.execute_query("SELECT 1", database="aurum_gold")

    assert qid == "qid-123"
    assert athena.started == [
        {
            "QueryString": "SELECT 1",
            "WorkGroup": "aurum-pipeline",
            "QueryExecutionContext": {"Catalog": "awsdatacatalog", "Database": "aurum_gold"},
            "ResultConfiguration": {"OutputLocation": "s3://bucket/athena-results/pipeline/"},
        }
    ]


def test_execute_query_omits_optional_database_and_result_config():
    athena = _FakeAthena()
    client = AthenaClient(
        AthenaSettings(staging_dir="", poll_interval_s=0.0),
        athena_client=athena,
        s3_client=_FakeS3(),
    )

    client.execute_query("SELECT 1")

    assert "Database" not in athena.started[0]["QueryExecutionContext"]
    assert "ResultConfiguration" not in athena.started[0]


@pytest.mark.parametrize("state", ["FAILED", "CANCELLED"])
def test_execute_query_raises_with_reason_and_id(state):
    athena = _FakeAthena(states=[(state, "SYNTAX_ERROR: line 1")], query_id="qid-bad")
    client = AthenaClient(
        AthenaSettings(poll_interval_s=0.0), athena_client=athena, s3_client=_FakeS3()
    )

    with pytest.raises(AthenaQueryError, match="SYNTAX_ERROR") as exc_info:
        client.execute_query("BAD SQL")

    assert exc_info.value.query_execution_id == "qid-bad"
    assert exc_info.value.state == state
    assert exc_info.value.reason == "SYNTAX_ERROR: line 1"


def test_execute_query_calls_stop_query_execution_on_timeout():
    athena = _FakeAthena(states=[("RUNNING", None)], query_id="qid-slow")
    client = AthenaClient(
        AthenaSettings(poll_interval_s=0.0, timeout_s=0.0),
        athena_client=athena,
        s3_client=_FakeS3(),
    )

    with pytest.raises(AthenaQueryError, match="timed out") as exc_info:
        client.execute_query("SELECT * FROM huge", timeout_s=0.0)

    assert athena.stopped == ["qid-slow"]
    assert exc_info.value.query_execution_id == "qid-slow"
    assert exc_info.value.state == "TIMEOUT"


def test_fetch_results_paginates_converts_types_and_reports_truncation():
    page_1 = {
        "ResultSet": {
            "ResultSetMetadata": {
                "ColumnInfo": [
                    {"Name": "id", "Type": "bigint"},
                    {"Name": "score", "Type": "decimal(18, 4)"},
                    {"Name": "active", "Type": "boolean"},
                    {"Name": "dt", "Type": "date"},
                    {"Name": "sym", "Type": "varchar"},
                ]
            },
            "Rows": [
                {"Data": [{"VarCharValue": n} for n in ["id", "score", "active", "dt", "sym"]]},
                {
                    "Data": [
                        {"VarCharValue": "1"},
                        {"VarCharValue": "1.25"},
                        {"VarCharValue": "true"},
                        {"VarCharValue": "2026-09-01"},
                        {"VarCharValue": "AAPL"},
                    ]
                },
            ],
        },
        "NextToken": "1",
    }
    page_2 = {
        "ResultSet": {
            "Rows": [
                {
                    "Data": [
                        {},
                        {"VarCharValue": "-0.5"},
                        {"VarCharValue": "false"},
                        {"VarCharValue": "2026-09-02"},
                        {"VarCharValue": "MSFT"},
                    ]
                },
                {
                    "Data": [
                        {"VarCharValue": "3"},
                        {"VarCharValue": "2.0"},
                        {"VarCharValue": "true"},
                        {"VarCharValue": "2026-09-03"},
                        {"VarCharValue": "NVDA"},
                    ]
                },
            ]
        }
    }
    athena = _FakeAthena(pages=[page_1, page_2])
    client = AthenaClient(
        AthenaSettings(poll_interval_s=0.0), athena_client=athena, s3_client=_FakeS3()
    )

    out = client.fetch_results("qid-123", max_rows=2)

    assert out["columns"] == ["id", "score", "active", "dt", "sym"]
    assert out["row_count"] == 2
    assert out["truncated"] is True
    assert out["rows"] == [
        [1, 1.25, True, "2026-09-01", "AAPL"],
        [None, -0.5, False, "2026-09-02", "MSFT"],
    ]

    exact = client.fetch_results("qid-123", max_rows=3)
    assert exact["row_count"] == 3
    assert exact["truncated"] is False


def test_query_rows_combines_execute_and_fetch():
    page = {
        "ResultSet": {
            "ResultSetMetadata": {"ColumnInfo": [{"Name": "n", "Type": "integer"}]},
            "Rows": [
                {"Data": [{"VarCharValue": "n"}]},
                {"Data": [{"VarCharValue": "42"}]},
            ],
        }
    }
    athena = _FakeAthena(pages=[page], query_id="qid-q")
    client = AthenaClient(
        AthenaSettings(poll_interval_s=0.0), athena_client=athena, s3_client=_FakeS3()
    )

    result = client.query_rows("SELECT 42 AS n", database="aurum_gold", max_rows=10)

    assert result["columns"] == ["n"]
    assert result["rows"] == [[42]]
    assert result["row_count"] == 1
    assert result["truncated"] is False
    assert result["query_execution_id"] == "qid-q"
    assert isinstance(result["elapsed_ms"], int)


def test_read_declared_types_and_missing_table():
    page = {
        "ResultSet": {
            "ResultSetMetadata": {
                "ColumnInfo": [
                    {"Name": "column_name", "Type": "varchar"},
                    {"Name": "data_type", "Type": "varchar"},
                ]
            },
            "Rows": [
                {"Data": [{"VarCharValue": "column_name"}, {"VarCharValue": "data_type"}]},
                {"Data": [{"VarCharValue": "symbol"}, {"VarCharValue": "varchar"}]},
                {"Data": [{"VarCharValue": "ret_21d"}, {"VarCharValue": "double"}]},
            ],
        }
    }
    client = AthenaClient(
        AthenaSettings(poll_interval_s=0.0),
        athena_client=_FakeAthena(pages=[page]),
        s3_client=_FakeS3(),
    )

    types = client.read_declared_types("aurum_gold", "mart_features")
    assert list(types.items()) == [("symbol", "varchar"), ("ret_21d", "double")]

    empty_page = {
        "ResultSet": {
            "ResultSetMetadata": {"ColumnInfo": [{"Name": "column_name", "Type": "varchar"}]},
            "Rows": [{"Data": [{"VarCharValue": "column_name"}]}],
        }
    }
    empty_client = AthenaClient(
        AthenaSettings(poll_interval_s=0.0),
        athena_client=_FakeAthena(pages=[empty_page]),
        s3_client=_FakeS3(),
    )
    with pytest.raises(ValueError, match="aurum_gold.missing does not exist"):
        empty_client.read_declared_types("aurum_gold", "missing")


def test_unload_to_parquet_streams_casts_and_cleans_s3(tmp_path: Path):
    s3 = _FakeS3()

    def _simulate_unload(kwargs):
        sql = kwargs["QueryString"]
        assert "FORMAT" in sql.upper() and "SNAPPY" in sql.upper()
        # Extract s3://bucket/athena-unload/<uuid>/
        dest = sql.split("TO '", 1)[1].split("'", 1)[0]
        prefix = dest.split("s3://lake-bucket/", 1)[1]
        shard_1 = pa.table(
            {
                "symbol": pa.array(["AAPL", "MSFT"], type=pa.string()),
                "ret": pa.array([0.01, None], type=pa.float64()),
            }
        )
        # All-null shard typed as null/double still conforms to target schema.
        shard_2 = pa.table(
            {
                "symbol": pa.array([None], type=pa.null()),
                "ret": pa.array([None], type=pa.null()),
            }
        )
        s3.objects[f"{prefix}part-0.parquet"] = _parquet_bytes(shard_1)
        s3.objects[f"{prefix}part-1.parquet"] = _parquet_bytes(shard_2)

    athena = _FakeAthena(on_start=_simulate_unload)
    settings = AthenaSettings(lake_bucket="lake-bucket", poll_interval_s=0.0)
    client = AthenaClient(settings, athena_client=athena, s3_client=s3)

    target = tmp_path / "panel.parquet"
    schema = pa.schema([("symbol", pa.string()), ("ret", pa.float32())])
    written = client.unload_to_parquet(
        "SELECT symbol, ret FROM aurum_gold.t", schema, target, database="aurum_gold"
    )

    assert written == 3
    frame = pd.read_parquet(target)
    assert frame["symbol"].iloc[:2].tolist() == ["AAPL", "MSFT"]
    assert pd.isna(frame["symbol"].iloc[2])
    assert pd.isna(frame["ret"].iloc[2])
    assert str(frame["ret"].dtype) == "float32"
    assert s3.objects == {}  # transient UNLOAD objects deleted
    assert list(tmp_path.glob("*.partial")) == []


def test_unload_to_parquet_cleans_s3_on_failure_and_empty_result(tmp_path: Path):
    s3 = _FakeS3()

    def _fail_after_partial_write(kwargs):
        dest = kwargs["QueryString"].split("TO '", 1)[1].split("'", 1)[0]
        prefix = dest.split("s3://lake-bucket/", 1)[1]
        s3.objects[f"{prefix}partial.parquet"] = b"junk"

    athena = _FakeAthena(
        states=[("FAILED", "GENERIC_INTERNAL_ERROR")],
        on_start=_fail_after_partial_write,
    )
    client = AthenaClient(
        AthenaSettings(lake_bucket="lake-bucket", poll_interval_s=0.0),
        athena_client=athena,
        s3_client=s3,
    )
    target = tmp_path / "panel.parquet"
    schema = pa.schema([("a", pa.float32())])

    with pytest.raises(AthenaQueryError, match="GENERIC_INTERNAL_ERROR"):
        client.unload_to_parquet("SELECT a FROM t", schema, target)

    assert s3.objects == {}
    assert not target.exists()
    assert list(tmp_path.glob("*.partial")) == []

    # Empty unload raises ValueError and leaves no file.
    empty_athena = _FakeAthena()
    empty_client = AthenaClient(
        AthenaSettings(lake_bucket="lake-bucket", poll_interval_s=0.0),
        athena_client=empty_athena,
        s3_client=s3,
    )
    with pytest.raises(ValueError, match="returned no rows"):
        empty_client.unload_to_parquet("SELECT a FROM t WHERE false", schema, target)
    assert not target.exists()


def test_unload_requires_lake_bucket(tmp_path: Path):
    client = AthenaClient(
        AthenaSettings(lake_bucket=None, poll_interval_s=0.0),
        athena_client=MagicMock(),
        s3_client=_FakeS3(),
    )
    with pytest.raises(ValueError, match="AURUM_LAKE_BUCKET"):
        client.unload_to_parquet(
            "SELECT 1", pa.schema([("a", pa.float32())]), tmp_path / "x.parquet"
        )


def test_delete_s3_keys_batches_at_1000():
    keys = [f"athena-unload/run/{i}.parquet" for i in range(2505)]
    s3 = _FakeS3({k: b"" for k in keys})
    client = AthenaClient(
        AthenaSettings(lake_bucket="lake-bucket"),
        athena_client=MagicMock(),
        s3_client=s3,
    )

    client._delete_s3_keys("lake-bucket", keys)

    assert [len(b) for b in s3.deleted_batches] == [1000, 1000, 505]
    assert s3.objects == {}

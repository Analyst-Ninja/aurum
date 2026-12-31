"""The pull path `test_loader.py` stops short of: Athena client construction,
type probing, and the two uncached `UNLOAD` branches of `load_training_frame`.
"""

from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from src.modeling.config import ModelingConfig
from src.modeling.data import loader


class _FakeAthenaClient:
    def __init__(self, max_date="2026-09-02", rows=None, declared=None):
        self.max_date = max_date
        self.rows = rows if rows is not None else {"symbol": ["AAPL", "MSFT"], "ret_21d": [0.1, 0.2]}
        self.declared = declared or {"symbol": "varchar", "ret_21d": "double"}
        self.unload_calls: list[tuple[str, pa.Schema, Path, str | None]] = []
        self.query_calls: list[tuple[str, str | None]] = []

    def query_rows(self, sql, database=None, max_rows=1000, timeout_s=None):
        self.query_calls.append((sql, database))
        if self.max_date is None:
            return {"rows": [[None]], "columns": ["max_date"], "truncated": False}
        return {"rows": [[self.max_date]], "columns": ["max_date"], "truncated": False}

    def read_declared_types(self, schema, table):
        if schema == "aurum_gold" and table == "missing":
            raise ValueError("aurum_gold.missing does not exist")
        return dict(self.declared)

    def unload_to_parquet(self, sql, schema, path, database=None):
        self.unload_calls.append((sql, schema, path, database))
        path.parent.mkdir(parents=True, exist_ok=True)
        table = pa.Table.from_pydict(self.rows, schema=schema)
        pq.write_table(table, path, compression="snappy")
        return table.num_rows


@pytest.fixture
def source_config():
    return ModelingConfig(
        source={
            "db_schema": "aurum_gold",
            "table": "mart_training_set",
            "region_env": "AWS_REGION",
            "workgroup_env": "AURUM_ATHENA_WORKGROUP",
            "staging_dir_env": "AURUM_ATHENA_STAGING_DIR",
            "lake_bucket_env": "AURUM_LAKE_BUCKET",
            "catalog_env": "AURUM_GLUE_CATALOG",
        },
        target="fwd_ret_5d_excess",
    ).source


def test_athena_settings_are_env_var_names_resolved_at_connect_time(source_config, monkeypatch):
    monkeypatch.setattr("src.utils.athena.load_env", lambda: None)
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.setenv("AURUM_ATHENA_WORKGROUP", "aurum-pipeline")
    monkeypatch.setenv("AURUM_ATHENA_STAGING_DIR", "s3://lake/results/")
    monkeypatch.setenv("AURUM_LAKE_BUCKET", "lake")
    monkeypatch.setenv("AURUM_GLUE_CATALOG", "awsdatacatalog")

    client = loader._build_client(source_config)

    assert client.settings.region == "us-west-2"
    assert client.settings.workgroup == "aurum-pipeline"
    assert client.settings.staging_dir == "s3://lake/results/"
    assert client.settings.lake_bucket == "lake"
    assert client.settings.catalog == "awsdatacatalog"


def test_declared_types_come_back_in_table_order():
    client = _FakeAthenaClient()
    types = loader.read_declared_types(client, "aurum_gold", "mart_training_set")
    assert list(types) == ["symbol", "ret_21d"]
    assert types["ret_21d"] == "double"


def test_a_missing_table_raises():
    client = _FakeAthenaClient()
    with pytest.raises(ValueError, match="aurum_gold.missing does not exist"):
        loader.read_declared_types(client, "aurum_gold", "missing")


@pytest.fixture
def fake_client():
    return _FakeAthenaClient()


@pytest.fixture
def config(tmp_path, fake_client, monkeypatch):
    monkeypatch.setattr(loader, "_build_client", lambda _source: fake_client)
    return ModelingConfig(
        source={"db_schema": "aurum_gold", "table": "mart_training_set"},
        target="fwd_ret_5d_excess",
        cache={"dir": tmp_path / "cache", "enabled": True},
    )


def test_the_pull_is_cached_against_the_tables_max_date(config, fake_client, tmp_path):
    frame = loader.load_training_frame(config)

    assert frame["symbol"].tolist() == ["AAPL", "MSFT"]
    assert str(frame["ret_21d"].dtype) == "float32"
    assert len(fake_client.unload_calls) == 1
    sql, _, _, db = fake_client.unload_calls[0]
    assert 'CAST("ret_21d" AS double) AS "ret_21d"' in sql
    assert db == "aurum_gold"
    assert (tmp_path / "cache" / "mart_training_set_2026-09-02.parquet").exists()


def test_a_second_call_reads_the_cache_rather_than_pulling_again(config, fake_client):
    loader.load_training_frame(config)
    loader.load_training_frame(config)

    assert len(fake_client.unload_calls) == 1


def test_only_the_requested_columns_come_back(config):
    frame = loader.load_training_frame(config, columns=["symbol"])

    assert list(frame.columns) == ["symbol"]


def test_with_the_cache_off_the_pull_spills_to_a_temporary_file(config, fake_client, tmp_path):
    config.cache.enabled = False

    frame = loader.load_training_frame(config)

    assert len(frame) == 2
    assert len(fake_client.unload_calls) == 1
    assert not (tmp_path / "cache").exists()


def test_an_empty_source_table_is_refused_before_anything_is_written(config, monkeypatch):
    empty = _FakeAthenaClient(max_date=None)
    monkeypatch.setattr(loader, "_build_client", lambda _source: empty)

    with pytest.raises(ValueError, match="is empty"):
        loader.load_training_frame(config)
    assert empty.unload_calls == []


def test_an_injected_table_name_never_reaches_the_query(config):
    config.source.table = 'mart"; drop table x --'

    with pytest.raises(ValueError, match="Invalid SQL identifier"):
        loader.load_training_frame(config)


def test_an_injected_schema_name_never_reaches_the_query(config):
    config.source.db_schema = "aurum_gold; drop table x"

    with pytest.raises(ValueError, match="Invalid SQL identifier"):
        loader.load_training_frame(config)


def test_the_cache_path_is_a_path_not_a_string(config):
    assert isinstance(config.cache.dir, Path)

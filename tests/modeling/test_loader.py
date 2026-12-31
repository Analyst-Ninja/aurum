from datetime import datetime

import pandas as pd
import pyarrow as pa
import pytest

from src.modeling.data.loader import (
    _validate_identifier,
    build_panel_query,
    load_training_frame,
)

# What information_schema reports for a slice of aurum_gold.mart_training_set.
DECLARED_TYPES = {
    "symbol": "varchar(16)",
    "date": "date",
    "revenue": "decimal(18, 4)",
    "ret_21d": "double",
    "roe_decile": "integer",
    "is_active": "boolean",
}


def test_panel_query_casts_every_number_to_double_with_aliases():
    query, schema = build_panel_query(DECLARED_TYPES, '"aurum_gold"."mart_training_set"')

    assert 'CAST("revenue" AS double) AS "revenue"' in query
    assert 'CAST("ret_21d" AS double) AS "ret_21d"' in query
    assert 'CAST("roe_decile" AS double) AS "roe_decile"' in query
    assert query.endswith('FROM "aurum_gold"."mart_training_set"')
    assert schema.field("revenue").type == pa.float32()
    assert schema.field("ret_21d").type == pa.float32()
    assert schema.field("roe_decile").type == pa.float32()


def test_panel_query_casts_dates_to_timestamp_and_preserves_varchar_and_boolean():
    query, schema = build_panel_query(DECLARED_TYPES, '"aurum_gold"."mart_training_set"')

    assert 'CAST("date" AS timestamp) AS "date"' in query
    assert '"symbol",' in query
    assert 'CAST("symbol"' not in query
    assert '"is_active"' in query
    assert schema.field("symbol").type == pa.string()
    assert schema.field("date").type == pa.timestamp("us")
    assert schema.field("is_active").type == pa.bool_()


def test_panel_query_supports_all_athena_numeric_and_text_types():
    declared = {
        "c_float": "float",
        "c_real": "real",
        "c_tiny": "tinyint",
        "c_small": "smallint",
        "c_int": "int",
        "c_big": "bigint",
        "c_ts": "timestamp(6)",
        "c_char": "char(2)",
        "c_str": "string",
    }
    query, schema = build_panel_query(declared, '"aurum_gold"."t"')

    for col in ("c_float", "c_real", "c_tiny", "c_small", "c_int", "c_big"):
        assert schema.field(col).type == pa.float32()
        assert f'CAST("{col}" AS double) AS "{col}"' in query
    assert schema.field("c_ts").type == pa.timestamp("us")
    assert 'CAST("c_ts" AS timestamp) AS "c_ts"' in query
    assert schema.field("c_char").type == pa.string()
    assert schema.field("c_str").type == pa.string()


def test_panel_query_keeps_column_order():
    _, schema = build_panel_query(DECLARED_TYPES, '"aurum_gold"."t"')

    assert schema.names == list(DECLARED_TYPES)


def test_panel_query_rejects_an_unsupported_type():
    with pytest.raises(ValueError, match="blob"):
        build_panel_query({"blob": "varbinary"}, '"aurum_gold"."t"')


def test_schema_is_identical_for_an_all_null_and_a_populated_chunk():
    _, schema = build_panel_query(DECLARED_TYPES, '"aurum_gold"."t"')
    columns = list(DECLARED_TYPES)

    empty = pd.DataFrame({column: pd.Series([None], dtype="object") for column in columns})
    populated = pd.DataFrame(
        {
            "symbol": ["AAPL"],
            "date": [datetime(2026, 9, 1)],
            "revenue": [1.5],
            "ret_21d": [0.01],
            "roe_decile": [7.0],
            "is_active": [True],
        }
    )

    for frame in (empty, populated):
        table = pa.Table.from_pandas(frame, schema=schema, preserve_index=False)
        assert table.schema.equals(schema)


def test_chunk_conversion_keeps_nulls_and_values():
    _, schema = build_panel_query(DECLARED_TYPES, '"aurum_gold"."t"')
    chunk = pd.DataFrame(
        {
            "symbol": ["AAPL", None],
            "date": [datetime(2026, 9, 1), None],
            "revenue": pd.Series([1.5, None], dtype="object"),
            "ret_21d": pd.Series([None, 0.02], dtype="object"),
            "roe_decile": pd.Series([7.0, None], dtype="object"),
            "is_active": pd.Series([True, None], dtype="object"),
        }
    )

    frame = pa.Table.from_pandas(chunk, schema=schema, preserve_index=False).to_pandas()

    assert frame["revenue"].iloc[0] == 1.5
    assert frame["revenue"].isna().iloc[1]
    assert frame["roe_decile"].iloc[0] == 7.0
    assert frame["roe_decile"].isna().iloc[1]
    assert frame["symbol"].iloc[0] == "AAPL"


def test_validate_identifier_rejects_injection():
    assert _validate_identifier("mart_training_set") == "mart_training_set"

    for bad in ('drop"', "a; select 1", "", "1bad"):
        with pytest.raises(ValueError):
            _validate_identifier(bad)


def test_load_training_frame_reads_the_cache_without_unloading(tmp_path, monkeypatch):
    """A current cache must short-circuit the pull, including the column subset."""
    from src.modeling.config import CacheConfig, ModelingConfig, SourceConfig
    from src.modeling.data import loader

    cached = pd.DataFrame(
        {"symbol": ["AAPL"], "ret_21d": [0.01], "roe_decile": [7.0]}
    )
    cached.to_parquet(tmp_path / "mart_training_set_2026-09-02.parquet", index=False)

    class _FakeClient:
        def query_rows(self, sql, database=None, max_rows=1000, timeout_s=None):
            assert database == "aurum_gold"
            return {"rows": [["2026-09-02"]], "columns": ["max_date"], "truncated": False}

        def read_declared_types(self, schema, table):
            pytest.fail("cache hit must not read declared types")

        def unload_to_parquet(self, *args, **kwargs):
            pytest.fail("cache hit must not call UNLOAD")

    monkeypatch.setattr(loader, "_build_client", lambda _source: _FakeClient())

    config = ModelingConfig(
        source=SourceConfig(db_schema="aurum_gold", table="mart_training_set"),
        target="fwd_ret_5d_excess",
        cache=CacheConfig(dir=tmp_path, enabled=True),
    )

    frame = load_training_frame(config, columns=["symbol", "roe_decile"])

    assert list(frame.columns) == ["symbol", "roe_decile"]
    assert frame["roe_decile"].iloc[0] == 7.0

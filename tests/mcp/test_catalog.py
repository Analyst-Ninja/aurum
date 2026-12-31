"""Catalog: dbt docs files first, live Athena information_schema as the fallback."""

import json

import pytest

from src.mcp import catalog


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(catalog, "_catalog", None)
    monkeypatch.setattr(catalog, "load_env", lambda: None)
    monkeypatch.setattr(catalog, "allowed_schemas", lambda: ["aurum_gold"])


def _write_dbt(tmp_path):
    node = "model.p.mart_a"
    (tmp_path / "catalog.json").write_text(
        json.dumps(
            {
                "nodes": {
                    node: {
                        "metadata": {"schema": "aurum_gold", "name": "mart_a"},
                        "columns": {
                            "b": {"name": "b", "type": "varchar", "index": 2},
                            "a": {"name": "a", "type": "date", "index": 1},
                        },
                    },
                    "model.p.br_x": {
                        "metadata": {"schema": "aurum_bronze", "name": "br_x"},
                        "columns": {},
                    },
                }
            }
        )
    )
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "nodes": {
                    node: {
                        "description": "A mart.",
                        "columns": {"a": {"description": "The date."}},
                    }
                }
            }
        )
    )


def test_dbt_files_give_types_descriptions_and_column_order(tmp_path):
    _write_dbt(tmp_path)

    tables = catalog.load_dbt(tmp_path, ["aurum_gold"])

    assert list(tables) == ["aurum_gold.mart_a"]  # aurum_bronze filtered out
    assert tables["aurum_gold.mart_a"]["description"] == "A mart."
    cols = tables["aurum_gold.mart_a"]["columns"]
    assert [c["name"] for c in cols] == ["a", "b"]
    assert cols[0] == {"name": "a", "type": "date", "description": "The date."}
    assert cols[1]["description"] == ""


def test_missing_files_give_an_empty_catalog(tmp_path):
    assert catalog.load_dbt(tmp_path, ["aurum_gold"]) == {}


def test_live_columns_sql_uses_trino_in_clause_and_validates_identifiers():
    sql = catalog._live_columns_sql(["aurum_gold", "aurum_silver"])
    assert "WHERE table_schema IN ('aurum_gold', 'aurum_silver')" in sql
    assert "AND table_name =" not in sql
    assert "ORDER BY table_schema, table_name, ordinal_position" in sql

    filtered = catalog._live_columns_sql(["aurum_gold"], table="mart_features")
    assert "AND table_name = 'mart_features'" in filtered

    with pytest.raises(ValueError, match="Invalid SQL identifier"):
        catalog._live_columns_sql(["aurum_gold' OR '1'='1"])
    with pytest.raises(ValueError, match="Invalid SQL identifier"):
        catalog._live_columns_sql(["aurum_gold"], table="x; DROP TABLE y")


def test_load_live_groups_information_schema_rows(monkeypatch):
    seen = {}

    def fake_run_select(sql, max_rows=None):
        seen["sql"] = sql
        seen["max_rows"] = max_rows
        return {
            "rows": [
                ["aurum_gold", "mart_a", "symbol", "varchar"],
                ["aurum_gold", "mart_a", "ret_21d", "double"],
            ]
        }

    monkeypatch.setattr(catalog, "run_select", fake_run_select)

    tables = catalog.load_live(["aurum_gold"], table="mart_a")

    assert "table_schema IN ('aurum_gold') AND table_name = 'mart_a'" in seen["sql"]
    assert tables == {
        "aurum_gold.mart_a": {
            "description": "",
            "columns": [
                {"name": "symbol", "type": "varchar", "description": ""},
                {"name": "ret_21d", "type": "double", "description": ""},
            ],
        }
    }


def test_an_empty_catalog_is_filled_live_once(tmp_path, monkeypatch):
    monkeypatch.setenv("AURUM_MCP_DBT_TARGET", str(tmp_path))
    calls = []

    def fake_live(schemas, table=None):
        calls.append(table)
        return {"aurum_gold.t": {"description": "", "columns": []}}

    monkeypatch.setattr(catalog, "load_live", fake_live)

    catalog.get_catalog()
    catalog.get_catalog()

    assert calls == [None]


def test_describe_miss_falls_back_to_live_and_caches(tmp_path, monkeypatch):
    _write_dbt(tmp_path)
    monkeypatch.setenv("AURUM_MCP_DBT_TARGET", str(tmp_path))
    calls = []

    def fake_live(schemas, table=None):
        calls.append(table)
        cols = [{"name": "z", "type": "integer", "description": ""}]
        return {"aurum_gold.new_t": {"description": "", "columns": cols}}

    monkeypatch.setattr(catalog, "load_live", fake_live)

    assert catalog.describe("aurum_gold", "new_t")["columns"][0]["name"] == "z"
    catalog.describe("aurum_gold", "new_t")

    assert calls == ["new_t"]  # second call served from memory


def test_unknown_table_and_disallowed_schema_raise(tmp_path, monkeypatch):
    _write_dbt(tmp_path)
    monkeypatch.setenv("AURUM_MCP_DBT_TARGET", str(tmp_path))
    monkeypatch.setattr(catalog, "load_live", lambda schemas, table=None: {})

    with pytest.raises(ValueError, match="not found"):
        catalog.describe("aurum_gold", "nope")
    with pytest.raises(ValueError, match="not allowed"):
        catalog.describe("aurum_bronze", "br_x")


def test_list_tables_only_returns_the_requested_schema(tmp_path, monkeypatch):
    _write_dbt(tmp_path)
    monkeypatch.setenv("AURUM_MCP_DBT_TARGET", str(tmp_path))

    assert catalog.list_tables("aurum_gold") == [
        {"table": "mart_a", "description": "A mart.", "columns": 2}
    ]


def test_a_failed_live_load_is_not_cached(tmp_path, monkeypatch):
    monkeypatch.setenv("AURUM_MCP_DBT_TARGET", str(tmp_path))  # no dbt files
    calls = []

    def flaky(schemas, table=None):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("AccessDenied")
        return {"aurum_gold.t": {"description": "", "columns": []}}

    monkeypatch.setattr(catalog, "load_live", flaky)

    with pytest.raises(RuntimeError, match="AccessDenied"):
        catalog.get_catalog()

    assert catalog.list_tables("aurum_gold") == [{"table": "t", "description": "", "columns": 0}]
    assert len(calls) == 2

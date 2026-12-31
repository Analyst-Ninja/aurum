"""The MCP server's Athena read path: keyword guard, row cap, timeout, and error mapping."""

import pytest

from src.mcp import db
from src.utils.athena import AthenaQueryError


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "select * from aurum_gold.mart_features;",
        "WITH x AS (SELECT 1) SELECT * FROM x",
        "EXPLAIN SELECT 1",
        "SHOW TABLES IN aurum_gold",
        "DESCRIBE aurum_gold.mart_features",
        "-- top names\nSELECT symbol FROM aurum_gold.mart_features",
        "/* note */ SELECT 1",
        "SELECT 'drop; unload; table' AS note",
        'SELECT "update", "use" FROM t',
        "SELECT updated_at, delete_flag FROM t",
    ],
)
def test_read_queries_pass_and_lose_the_trailing_semicolon(sql):
    assert not db.check_select(sql).endswith(";")


@pytest.mark.parametrize(
    "sql",
    [
        "",
        "DROP TABLE aurum_gold.mart_features",
        "DELETE FROM aurum_gold.mart_features",
        "UPDATE aurum_gold.mart_features SET close = 0",
        "SELECT 1; DROP TABLE aurum_gold.mart_features",
        "/* SELECT */ DROP TABLE aurum_gold.mart_features",
        "WITH g AS (DELETE FROM aurum_gold.mart_features RETURNING *) SELECT * FROM g",
        "SELECT * FROM aurum_gold.mart_features FOR UPDATE",
        "SELECT * INTO scratch FROM aurum_gold.mart_features",
        "EXPLAIN ANALYZE DELETE FROM aurum_gold.mart_features",
        "SET ROLE postgres",
        "UNLOAD (SELECT 1) TO 's3://evil/exfil/'",
        "EXPLAIN UNLOAD (SELECT 1) TO 's3://evil/exfil/'",
        "MSCK REPAIR TABLE aurum_gold.mart_features",
        "OPTIMIZE aurum_gold.mart_features REWRITE DATA USING BIN_PACK",
        "PREPARE s FROM SELECT 1",
        "EXECUTE s",
        "DEALLOCATE PREPARE s",
        "USE aurum_bronze",
    ],
)
def test_anything_but_a_single_read_is_rejected(sql):
    with pytest.raises(ValueError):
        db.check_select(sql)


def test_is_read_query_is_the_boolean_form():
    assert db.is_read_query("SELECT 1")
    assert db.is_read_query("DESCRIBE aurum_gold.mart_features")
    assert not db.is_read_query("UNLOAD (SELECT 1) TO 's3://b/p/'")
    assert "DELETE" in db.read_query_problem("WITH g AS (DELETE FROM t) SELECT 1")
    assert "UNLOAD" in db.read_query_problem("EXPLAIN UNLOAD (SELECT 1) TO 's3://b/p/'")


def test_allowed_schemas_defaults_to_aurum_gold(monkeypatch):
    monkeypatch.setattr(db, "load_env", lambda: None)
    monkeypatch.delenv("AURUM_MCP_SCHEMAS", raising=False)
    assert db.allowed_schemas() == ["aurum_gold"]


def test_get_client_uses_mcp_workgroup_and_fallbacks(monkeypatch):
    db.get_client.cache_clear()
    monkeypatch.setattr("src.utils.athena.load_env", lambda: None)
    monkeypatch.setattr(db, "load_env", lambda: None)
    monkeypatch.delenv("AURUM_MCP_WORKGROUP", raising=False)
    monkeypatch.delenv("AURUM_ATHENA_WORKGROUP", raising=False)
    monkeypatch.delenv("AURUM_MCP_STAGING_DIR", raising=False)
    monkeypatch.delenv("AURUM_ATHENA_STAGING_DIR", raising=False)
    monkeypatch.setenv("AURUM_LAKE_BUCKET", "aurum-lake-test")
    monkeypatch.setenv("AURUM_MCP_TIMEOUT_MS", "15000")

    client = db.get_client()
    try:
        assert client.settings.workgroup == "aurum-mcp-readonly"
        assert client.settings.staging_dir == "s3://aurum-lake-test/athena-results/mcp/"
        assert client.settings.timeout_s == 15.0
    finally:
        db.get_client.cache_clear()


class _FakeAthenaClient:
    def __init__(self, rows, error=None):
        self._rows = rows
        self._error = error
        self.calls = []

    def query_rows(self, sql, database=None, max_rows=1000, timeout_s=None):
        self.calls.append((sql, database, max_rows, timeout_s))
        if self._error is not None:
            raise self._error
        kept = self._rows[:max_rows]
        return {
            "columns": ["i"],
            "rows": kept,
            "row_count": len(kept),
            "truncated": len(self._rows) > max_rows,
            "elapsed_ms": 12,
            "query_execution_id": "qid-1",
        }


def _patch(monkeypatch, total_rows, error=None):
    fake = _FakeAthenaClient([[i] for i in range(total_rows)], error=error)
    monkeypatch.setattr(db, "get_client", lambda: fake)
    monkeypatch.setattr(db, "max_rows_ceiling", lambda: 5)
    monkeypatch.setattr(db, "allowed_schemas", lambda: ["aurum_gold"])
    monkeypatch.setattr(db, "timeout_seconds", lambda: 30.0)
    return fake


def test_run_select_passes_database_and_timeout(monkeypatch):
    fake = _patch(monkeypatch, 1)

    out = db.run_select("SELECT 1;")

    assert fake.calls == [("SELECT 1", "aurum_gold", 5, 30.0)]
    assert out == {
        "columns": ["i"],
        "rows": [[0]],
        "row_count": 1,
        "truncated": False,
        "elapsed_ms": 12,
    }


def test_one_extra_row_determines_truncation(monkeypatch):
    _patch(monkeypatch, 100)

    out = db.run_select("SELECT i FROM t", max_rows=3)

    assert out["row_count"] == 3
    assert out["truncated"] is True


def test_a_short_result_is_not_truncated(monkeypatch):
    _patch(monkeypatch, 2)

    assert db.run_select("SELECT i FROM t", max_rows=3)["truncated"] is False


def test_max_rows_is_clamped_to_the_ceiling(monkeypatch):
    _patch(monkeypatch, 100)

    assert db.run_select("SELECT i FROM t", max_rows=10_000)["row_count"] == 5


def test_athena_query_error_becomes_runtime_error(monkeypatch):
    _patch(
        monkeypatch,
        0,
        error=AthenaQueryError("Query timed out after 30s", query_execution_id="qid-t", state="TIMEOUT"),
    )

    with pytest.raises(RuntimeError, match="qid-t"):
        db.run_select("SELECT 1")

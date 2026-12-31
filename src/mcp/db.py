"""Read-only Amazon Athena access for the MCP server.

Safety is the IAM role and workgroup's job, not this module's: the EC2 MCP host runs
queries in ``aurum-mcp-readonly`` (1 GB scan cutoff, read-only Glue/S3 scope limited to
``aurum_gold`` and ``aurum_silver``) with a timeout that calls ``stop_query_execution``.
``check_select`` only exists to turn the obvious mistakes into a clear error before Athena
turns them into an opaque one.

stdout is the JSON-RPC stream under the stdio transport, so everything here logs to stderr.
"""

import logging
import os
import re
import sys
import time
from functools import lru_cache
from typing import Any

from src.utils.athena import AthenaClient, AthenaQueryError, AthenaSettings
from src.utils.env import load_env

logging.basicConfig(level=logging.INFO, stream=sys.stderr)
logger = logging.getLogger("aurum.mcp")

ALLOWED_FIRST_WORDS = ("select", "with", "explain", "show", "describe")


def allowed_schemas() -> list[str]:
    load_env()
    raw = os.getenv("AURUM_MCP_SCHEMAS", "aurum_gold")
    return [s.strip() for s in raw.split(",") if s.strip()]


def max_rows_ceiling() -> int:
    load_env()
    return int(os.getenv("AURUM_MCP_MAX_ROWS", "1000"))


def timeout_seconds() -> float:
    load_env()
    return int(os.getenv("AURUM_MCP_TIMEOUT_MS", "30000")) / 1000.0


@lru_cache(maxsize=1)
def get_client() -> AthenaClient:
    """Build the Athena client on first use, so importing the server never touches AWS."""
    settings = AthenaSettings.from_env(
        workgroup_env="AURUM_MCP_WORKGROUP",
        workgroup_default="aurum-mcp-readonly",
        workgroup_fallback_env="AURUM_ATHENA_WORKGROUP",
        staging_dir_env="AURUM_MCP_STAGING_DIR",
        staging_dir_fallback_env="AURUM_ATHENA_STAGING_DIR",
        staging_dir_subdir="mcp",
        timeout_s=timeout_seconds(),
    )
    return AthenaClient(settings)


# One left-to-right pass so a `--` inside a string is not a comment and a `;` inside a
# string is not a statement break. Order matters: dollar-quotes before plain strings.
_NOISE = re.compile(
    r"""--[^\n]*|/\*.*?\*/|\$(\w*)\$.*?\$\1\$|'(?:[^']|'')*'|"(?:[^"]|"")*" """.strip(),
    re.DOTALL,
)

# Whole-word hits anywhere in the query. `INTO` catches SELECT ... INTO, `UPDATE` catches
# FOR UPDATE row locks, and Athena/Iceberg mutation & exfiltration verbs (`UNLOAD`, `MSCK`,
# `OPTIMIZE`, `PREPARE`, `EXECUTE`, `DEALLOCATE`, `USE`) are blocked even after EXPLAIN.
WRITE_WORDS = frozenset(
    "insert update delete merge drop create alter truncate grant revoke copy into "
    "call do lock vacuum reindex cluster refresh comment set reset "
    "unload msck optimize prepare execute deallocate use".split()
)


def read_query_problem(sql: str) -> str | None:
    """Why ``sql`` is not a single read query, or ``None`` if it looks like one.

    Comments and quoted text are blanked first, so keywords inside a string literal or a
    quoted column name neither trip the check nor hide behind it. This is a screen, not a
    parser: the IAM policy and read-only workgroup are what actually stop a write.
    """
    bare = _NOISE.sub(" ", sql).strip().rstrip(";").strip()
    if not bare:
        return "Empty query."
    if ";" in bare:
        return "Only one statement per call."
    words = re.findall(r"[a-z_]+", bare.lower())
    if not words or words[0] not in ALLOWED_FIRST_WORDS:
        return f"Only read queries are allowed (start with {', '.join(ALLOWED_FIRST_WORDS)})."
    hit = sorted(WRITE_WORDS.intersection(words))
    if hit:
        return f"Not a read query: contains {', '.join(hit).upper()}."
    return None


def is_read_query(sql: str) -> bool:
    return read_query_problem(sql) is None


def check_select(sql: str) -> str:
    """Return ``sql`` without a trailing ``;``, or raise ``ValueError`` saying why not."""
    problem = read_query_problem(sql)
    if problem:
        raise ValueError(problem)
    return sql.strip().rstrip(";").strip()


def error_message(error: AthenaQueryError) -> str:
    """Clean message plus Athena query execution id and state."""
    logger.error("query failed: %s", error)
    return str(error)


def run_select(sql: str, max_rows: int | None = None) -> dict[str, Any]:
    """Run one read query against Athena and return at most ``max_rows`` rows.

    Fetches up to ``max_rows + 1`` so ``truncated`` is a fact rather than a guess.
    """
    cleaned = check_select(sql)
    limit = min(max_rows or max_rows_ceiling(), max_rows_ceiling())
    schemas = allowed_schemas()
    database = schemas[0] if schemas else None
    started = time.perf_counter()
    try:
        result = get_client().query_rows(
            cleaned, database=database, max_rows=limit, timeout_s=timeout_seconds()
        )
    except AthenaQueryError as error:
        raise RuntimeError(error_message(error)) from None

    elapsed_ms = result.get("elapsed_ms", round((time.perf_counter() - started) * 1000))
    rows = [[_jsonable(v) for v in row] for row in result["rows"][:limit]]
    truncated = bool(result.get("truncated", len(result["rows"]) > limit))
    logger.info(
        "qid=%s rows=%d truncated=%s ms=%d",
        result.get("query_execution_id"),
        len(rows),
        truncated,
        elapsed_ms,
    )
    return {
        "columns": result["columns"],
        "rows": rows,
        "row_count": len(rows),
        "truncated": truncated,
        "elapsed_ms": elapsed_ms,
    }


def _jsonable(value: Any) -> Any:
    """Dates and Decimals are not JSON; everything else passes through."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)

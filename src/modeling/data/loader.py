"""Read the training panel out of Amazon Athena (Iceberg), cached to Parquet.

The pull is the dominant cost of iterating on a model — ~2.9M rows by ~228 columns —
and the warehouse only changes when dbt runs. So the frame is cached against the
source table's ``max(date)`` and re-read from disk until the warehouse moves on.

The panel never exists in memory twice: Athena executes ``UNLOAD`` to Snappy Parquet
in S3, each shard is streamed through PyArrow into a local Parquet file, the transient
S3 objects are deleted in a ``finally:`` block, and only the finished file is read back.
"""

import logging
import re
import tempfile
from pathlib import Path

import pandas as pd
import pyarrow as pa

from src.modeling.config import ModelingConfig, SourceConfig
from src.utils.athena import AthenaClient, AthenaSettings, validate_identifier

logger = logging.getLogger(__name__)

# How each Athena/Trino type is pulled, keyed on the base data_type reported by
# information_schema.columns (prefix-matched to handle decimal(p, s), varchar(n),
# timestamp(p)): what to cast it to in SQL (None = take it as it comes) and the
# Arrow type it lands as.
#
# float32 for every number is deliberate, integers included. The panel's integer
# columns are ranks and flags (`*_decile`, `fold_id`, `day_of_week`) whose values are
# exact in float32, LightGBM consumes floats and NaNs natively, and a nullable integer
# comes back out of Parquet as float64 regardless.
ATHENA_PULL_TYPES: dict[str, tuple[str | None, pa.DataType]] = {
    "double": ("double", pa.float32()),
    "real": ("double", pa.float32()),
    "float": ("double", pa.float32()),
    "decimal": ("double", pa.float32()),
    "tinyint": ("double", pa.float32()),
    "smallint": ("double", pa.float32()),
    "integer": ("double", pa.float32()),
    "int": ("double", pa.float32()),
    "bigint": ("double", pa.float32()),
    "date": ("timestamp", pa.timestamp("us")),
    "timestamp": ("timestamp", pa.timestamp("us")),
    "varchar": (None, pa.string()),
    "char": (None, pa.string()),
    "string": (None, pa.string()),
    "boolean": (None, pa.bool_()),
}

_validate_identifier = validate_identifier


def _lookup_pull_type(data_type: str) -> tuple[str | None, pa.DataType] | None:
    """Match an Athena/Trino ``data_type`` string against ``ATHENA_PULL_TYPES``."""
    base = re.split(r"[\s(]", data_type.strip().lower(), maxsplit=1)[0]
    return ATHENA_PULL_TYPES.get(base)


def _build_client(source: SourceConfig) -> AthenaClient:
    """Resolve the configured env var names into an ``AthenaClient``."""
    settings = AthenaSettings.from_env(
        region_env=source.region_env,
        workgroup_env=source.workgroup_env,
        staging_dir_env=source.staging_dir_env,
        catalog_env=source.catalog_env,
        lake_bucket_env=source.lake_bucket_env,
    )
    return AthenaClient(settings)


def build_panel_query(
    declared_types: dict[str, str], qualified: str
) -> tuple[str, pa.Schema]:
    """Return the Trino select statement and the Parquet schema it produces.

    Both come from the same declared types, so the SQL and the file schema cannot
    drift apart. Aliased ``CAST(... AS type) AS "column"`` keeps column names intact
    in Athena ``UNLOAD`` output (otherwise Trino names cast columns ``_col0``, ...).
    """
    unknown = {
        column: data_type
        for column, data_type in declared_types.items()
        if _lookup_pull_type(data_type) is None
    }
    if unknown:
        raise ValueError(f"Unsupported Athena types: {unknown}")

    selected = []
    fields = []
    for column, data_type in declared_types.items():
        cast_to, arrow_type = _lookup_pull_type(data_type)  # type: ignore[misc]
        if cast_to:
            selected.append(f'CAST("{column}" AS {cast_to}) AS "{column}"')
        else:
            selected.append(f'"{column}"')
        fields.append((column, arrow_type))
    return f"SELECT {', '.join(selected)} FROM {qualified}", pa.schema(fields)


def read_declared_types(
    client: AthenaClient, schema: str, table: str
) -> dict[str, str]:
    """Return ``{column: Athena data_type}`` in table order."""
    return client.read_declared_types(schema, table)


def load_training_frame(
    config: ModelingConfig, columns: list[str] | None = None
) -> pd.DataFrame:
    """Return the source table, from the Parquet cache when it is current.

    ``columns`` is passed through to the Parquet read, so a run that only needs the
    selected features never materialises the other ~190.
    """
    schema_name = validate_identifier(config.source.db_schema)
    table = validate_identifier(config.source.table)
    qualified = f'"{schema_name}"."{table}"'

    client = _build_client(config.source)
    max_result = client.query_rows(
        f'SELECT MAX("date") AS max_date FROM {qualified}',
        database=schema_name,
        max_rows=1,
    )
    max_date = max_result["rows"][0][0] if max_result["rows"] else None
    if max_date is None:
        raise ValueError(f"{schema_name}.{table} is empty")

    cache_path = config.cache.dir / f"{table}_{max_date}.parquet"
    if config.cache.enabled and cache_path.exists():
        logger.info("Reading cached frame from %s", cache_path)
        return pd.read_parquet(cache_path, columns=columns)

    logger.info("Reading %s from Athena (max date %s)", qualified, max_date)
    declared_types = read_declared_types(client, schema_name, table)
    query, schema = build_panel_query(declared_types, qualified)

    if config.cache.enabled:
        client.unload_to_parquet(query, schema, cache_path, database=schema_name)
        logger.info("Cached frame to %s", cache_path)
        return pd.read_parquet(cache_path, columns=columns)

    with tempfile.TemporaryDirectory() as tmp:
        spill = Path(tmp) / f"{table}.parquet"
        client.unload_to_parquet(query, schema, spill, database=schema_name)
        return pd.read_parquet(spill, columns=columns)

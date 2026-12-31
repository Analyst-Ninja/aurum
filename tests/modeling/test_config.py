from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from src.modeling.config import load_config

VALID = {
    "source": {
        "db_schema": "aurum_gold",
        "table": "mart_training_set",
        "predict_table": "mart_features",
        "region_env": "AWS_REGION",
        "workgroup_env": "AURUM_ATHENA_WORKGROUP",
        "staging_dir_env": "AURUM_ATHENA_STAGING_DIR",
        "lake_bucket_env": "AURUM_LAKE_BUCKET",
        "catalog_env": "AURUM_GLUE_CATALOG",
    },
    "target": "fwd_ret_5d_excess",
}


def write_config(tmp_path: Path, config: dict) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config))
    return path


def test_valid_config_round_trips(tmp_path):
    config = load_config(write_config(tmp_path, VALID))

    assert config.source.db_schema == "aurum_gold"
    assert config.source.table == "mart_training_set"
    assert config.target == "fwd_ret_5d_excess"
    # Cache section is optional and defaults.
    assert config.cache.enabled is True
    assert config.cache.dir == Path("data/training")


def test_source_defaults_to_athena_gold(tmp_path):
    config = load_config(write_config(tmp_path, {"source": {}, "target": "fwd_ret_5d_excess"}))

    assert config.source.db_schema == "aurum_gold"
    assert config.source.table == "mart_training_set"
    assert config.source.predict_table == "mart_features"
    assert config.source.workgroup_env == "AURUM_ATHENA_WORKGROUP"
    assert config.source.lake_bucket_env == "AURUM_LAKE_BUCKET"


def test_unknown_key_raises_naming_the_key(tmp_path):
    path = write_config(tmp_path, {**VALID, "targt": "fwd_ret_5d"})

    with pytest.raises(ValidationError, match="targt"):
        load_config(path)


def test_unknown_nested_key_raises_naming_the_key(tmp_path):
    config = {**VALID, "source": {**VALID["source"], "schema": "aurum_gold"}}

    path = write_config(tmp_path, config)

    with pytest.raises(ValidationError, match="schema"):
        load_config(path)


def test_missing_required_key_raises(tmp_path):
    config = {k: v for k, v in VALID.items() if k != "target"}

    path = write_config(tmp_path, config)

    with pytest.raises(ValidationError, match="target"):
        load_config(path)

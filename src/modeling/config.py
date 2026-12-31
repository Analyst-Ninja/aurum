"""Run configuration for the modelling subsystem.

One YAML fully specifies a run, mirroring the ingestion framework. Athena settings are
env var *names*, resolved at query time from the repo-root ``.env``.

Every model forbids extra keys, so a mistyped one fails at load with the offending
key named rather than being silently ignored.
"""

import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from src.utils.config_reader import read_config


def _default_num_threads() -> int:
    """LightGBM threads: 4 locally, whatever ``AURUM_NUM_THREADS`` says on a server.

    The default below is tuned for an Apple Silicon laptop and its reasoning does not
    travel — see ModelParams.num_threads. Fargate vCPUs are homogeneous, so a task given
    8 of them should use 8, and pinning to 4 would leave half the task idle for the whole
    fit. The ECS train task definition sets this; nothing sets it on a laptop.
    """
    # Stripped, so a whitespace-only value from a mis-rendered template reads as unset
    # rather than as a parse error.
    override = (os.getenv("AURUM_NUM_THREADS") or "").strip()
    if not override:
        return 4
    try:
        threads = int(override)
    except ValueError as error:
        raise ValueError(
            f"AURUM_NUM_THREADS must be an integer, got {override!r}"
        ) from error
    if threads < 1:
        raise ValueError(f"AURUM_NUM_THREADS must be >= 1, got {threads}")
    return threads


class SourceConfig(BaseModel):
    """The warehouse table a run reads from."""

    model_config = ConfigDict(extra="forbid")

    db_schema: str = "aurum_gold"
    table: str = "mart_training_set"
    # Inference reads the feature mart, which by construction has no target columns —
    # that is what makes the manifest replay a real check rather than a formality.
    predict_table: str = "mart_features"
    # Env var NAMES, not values.
    region_env: str = "AWS_REGION"
    workgroup_env: str = "AURUM_ATHENA_WORKGROUP"
    staging_dir_env: str = "AURUM_ATHENA_STAGING_DIR"
    lake_bucket_env: str = "AURUM_LAKE_BUCKET"
    catalog_env: str = "AURUM_GLUE_CATALOG"


class CacheConfig(BaseModel):
    """Local Parquet cache of the source table."""

    model_config = ConfigDict(extra="forbid")

    dir: Path = Path("data/training")
    enabled: bool = True


# Columns a model may never see. Explicit, never inferred from a suffix or prefix —
# the panel contains two traps that make pattern matching wrong:
#   * 37 columns end in `_decile`; the 37th is `fwd_ret_5d_xs_decile`, a target.
#   * 12 columns start with `market_`, but only the 7 listed below are date-constant.
#     `market_cap_z`, `market_cap_decile`, `market_cap_vs_sector` and
#     `market_corr_252d` are per-symbol features a prefix rule would wrongly drop.
LEAKAGE_COLUMNS = [
    "fwd_ret_5d",
    "fwd_ret_21d",
    "fwd_ret_5d_excess",
    "fwd_ret_5d_xs_decile",
    "label_up_5d",
    "fold_id",
]

# `symbol` and `date` index the panel. The two fiscal timestamps are dropped because
# they are datetimes — `days_since_available` already carries the staleness numerically.
# `period_type` describes the filing, not the company.
IDENTIFIER_COLUMNS = [
    "symbol",
    "date",
    "period_type",
    "fiscal_period_end",
    "fundamental_available_from",
]

# Absolute levels. A tree splits on a threshold, and `market_cap > 5e10` means
# top-decile in 2001 and mid-cap in 2026 — across a 26-year panel that split encodes
# *when*, not a relationship. Every one has a `_z` / `_decile` / `_vs_sector`
# counterpart in GOLD that says the same thing as a position within that day's
# universe, and those are kept. The market-level series are excluded for a different
# reason: they are identical across all symbols on a date, so they carry zero
# ranking information.
NON_STATIONARY_COLUMNS = [
    "adj_close",
    "close_raw",
    "market_cap",
    "enterprise_value",
    "revenue",
    "net_income",
    "total_assets",
    "total_equity",
    "total_debt",
    "shares_outstanding",
    "adv_21d",
    "dollar_volume",
    "ma_10",
    "ma_20",
    "ma_50",
    "ma_200",
    "high_252d",
    "low_252d",
    "market_ret_1d",
    "market_ret_21d",
    "market_ret_63d",
    "market_vol_21d",
    "market_vol_63d",
    "market_breadth",
    "market_xs_dispersion",
]

CATEGORICAL_COLUMNS = ["sector", "industry"]


class PreprocessConfig(BaseModel):
    """Row filters, column policy and target transforms.

    Deliberately thin: GOLD already winsorizes, z-scores, deciles and sector-centres
    per date, and this layer must not repeat any of it.
    """

    model_config = ConfigDict(extra="forbid")

    # Drop each symbol's first year. Features built on a 252-row window are computed
    # over a partial window before that, and the missingness correlates with
    # recently-listed companies — a real but era-specific pattern.
    warmup_bars: int = 252
    # A per-date z-score or decile over a handful of names is noise. Drops nothing on
    # the current universe (the thinnest date carries 311 symbols); it is a guard.
    min_cross_section: int = 100
    winsorize_lower: float = 0.01
    winsorize_upper: float = 0.99
    standardize_per_date: bool = True

    leakage_columns: list[str] = LEAKAGE_COLUMNS
    identifier_columns: list[str] = IDENTIFIER_COLUMNS
    non_stationary_columns: list[str] = NON_STATIONARY_COLUMNS
    categorical_columns: list[str] = CATEGORICAL_COLUMNS

    # The narrowed run. None means "every column the deny-lists leave", which is the
    # full-feature baseline. Set from the SHAP ranking, it restricts the matrix to the
    # selected features *after* the deny-lists, so an allow-list can never re-admit a
    # target column. See `docs/modeling/feature-selection-shap.md` §6.
    allow_list: list[str] | None = None


class SplitConfig(BaseModel):
    """Purged, embargoed, expanding walk-forward."""

    model_config = ConfigDict(extra="forbid")

    # Label horizon in trading days. Consecutive rows share four of five label days,
    # so training rows this close to a validation window overlap it.
    horizon: int = 5
    # Extra days dropped *after* a validation window. Under an expanding window a
    # later fold trains on the period right after an earlier validation window, and
    # serial correlation carries information backwards across that boundary.
    embargo: int = 10
    # 321 monthly folds: 1-120 burn-in, 121-297 evaluation, 298-321 holdout.
    burn_in_folds: int = 120
    eval_end_fold: int = 297
    refit_every: int = 12
    # Half-life in years for sample-weight decay. None = uniform weights.
    decay_half_life_years: float | None = None


class ModelParams(BaseModel):
    """One LightGBM configuration.

    The defaults regularize far harder than the library's. `min_child_samples=20`
    would let a leaf fit 20 rows out of 2.7M on a target whose R2 is single-digit
    basis points, and `feature_fraction` is low because the `_z` / `_decile` /
    `_vs_sector` triplets are heavily collinear — sampling columns decorrelates the
    trees.
    """

    model_config = ConfigDict(extra="forbid")

    objective: str = "regression"
    num_leaves: int = 31
    min_child_samples: int = 2000
    learning_rate: float = 0.03
    feature_fraction: float = 0.4
    bagging_fraction: float = 0.7
    bagging_freq: int = 1
    lambda_l2: float = 10.0
    # A cap, not a target — early stopping on IC decides where to stop.
    n_estimators: int = 1500
    early_stopping_rounds: int = 100
    verbosity: int = -1
    seed: int = 42

    # Resource limits, tuned for an Apple Silicon laptop rather than a server.
    #
    # LightGBM has no Metal backend — its GPU support is OpenCL and CUDA only, and the
    # PyPI wheel is CPU-only regardless — so the M-series GPU cannot be used here. The
    # levers that do work are threads and bin count.
    #
    # num_threads counts *performance* cores, not all cores. An M4 has 4P + 6E; every
    # boosting iteration ends at a barrier, so scheduling work onto the slow E-cores
    # makes all ten threads wait on the slowest. Four is usually faster than ten, and
    # markedly cooler.
    #
    # That argument is specific to a big.LITTLE laptop and does NOT hold on Fargate,
    # where every vCPU is the same speed. A task sized at 8 vCPU that pinned this to 4
    # would leave half of what it is paying for idle for the whole fit, so the ECS train
    # task sets AURUM_NUM_THREADS to its vCPU count. An explicit value in the YAML still
    # wins over both.
    num_threads: int = Field(default_factory=_default_num_threads)
    # 63 rather than the default 255. The binned dataset is the dominant allocation,
    # and a quarter of the bins is a quarter of the memory plus faster histograms. The
    # features are already z-scores, deciles and ratios, so finer bins buy little on a
    # target this noisy.
    max_bin: int = 63
    # Skip LightGBM's row-wise/col-wise auto-detection, which builds both and measures.
    force_col_wise: bool = True


class TrainConfig(BaseModel):
    """The hyperparameter search, such as it is.

    A list, so widening the search is a YAML edit. It stays at one entry by default:
    the design defers Optuna because a large search over a noisy objective
    manufactures overfitting and inflates `n_configs_tried`, which then deflates
    every Sharpe reported downstream.
    """

    model_config = ConfigDict(extra="forbid")

    grid: list[ModelParams] = [ModelParams()]


class SelectConfig(BaseModel):
    """SHAP feature selection (#55)."""

    model_config = ConfigDict(extra="forbid")

    # Full 2.7M x 193 tree SHAP is hours of compute for no extra precision in a
    # ranking. Sampled per date rather than uniformly: the universe grows from ~320
    # names in 2000 to ~500 in 2026, so a uniform draw quietly ranks on recent years.
    sample_rows: int = 200_000
    # SHAP splits credit across correlated features, and GOLD ships most features in
    # three cross-sectional variants (`ret_21d`, `ret_21d_z`, `ret_21d_decile`), so
    # each looks mediocre while jointly mattering. Cluster, then rank cluster leaders.
    corr_threshold: float = 0.95
    cum_share: float = 0.95
    # The cap exists because a flat importance profile lets 150 features at 0.6% each
    # clear a 95% cumulative bar.
    max_features: int = 40
    # Stability is measured across contiguous chronological blocks of one final model,
    # not across refits — the fold boosters are freed during training. A feature that
    # only matters in one era shows up as a large std.
    n_era_blocks: int = 5
    seed_path: Path = Path("src/transformation/aurum_dwh/seeds/selected_features.csv")


class BacktestConfig(BaseModel):
    """Portfolio simulation (#56). Decisions are emitted, never auto-traded."""

    model_config = ConfigDict(extra="forbid")

    cost_bps_grid: list[float] = [0.0, 5.0, 10.0, 20.0]
    half_spread_bps: float = 5.0
    # Square-root impact coefficient. Assumed, not calibrated — see
    # `docs/modeling/backtesting.md` §9 gap 4.
    impact_k: float = 0.1
    n_shuffles: int = 500
    seed: int = 42


class ExportConfig(BaseModel):
    """Where a finished run's artifacts are published for a human to read (#75).

    The bucket is deliberately not defaulted: its name carries the AWS account id, so it
    is supplied by Terraform through `AURUM_ARTIFACTS_BUCKET` rather than committed here.
    """

    model_config = ConfigDict(extra="forbid")

    bucket: str | None = None
    prefix: str = "runs"
    # The one artifact that grows with the universe and that nobody opens by hand — the
    # tearsheet and equity curve already carry everything a review needs.
    exclude: list[str] = ["backtest/positions.parquet"]


class ModelingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: SourceConfig
    target: str
    cache: CacheConfig = CacheConfig()
    preprocess: PreprocessConfig = PreprocessConfig()
    splits: SplitConfig = SplitConfig()
    train: TrainConfig = TrainConfig()
    select: SelectConfig = SelectConfig()
    backtest: BacktestConfig = BacktestConfig()
    export: ExportConfig = ExportConfig()
    # Manifests land here. GH-53's registry moves them under a version directory.
    output_dir: Path = Path("models")


def load_config(config_path: str | Path) -> ModelingConfig:
    """Read and validate a run config."""
    return ModelingConfig(**read_config(Path(config_path)))

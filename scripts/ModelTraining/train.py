#!/usr/bin/env python3
"""Train and package a deterministic, offline ONNX stock-return classifier."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import math
import platform
import re
import shutil
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import onnx
import sklearn
from skl2onnx import convert_sklearn
from skl2onnx.common.data_types import FloatTensorType
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler


MANIFEST_VERSION = 1
FEATURE_SCHEMA_VERSION = 1
DATASET_SCHEMA_VERSION = 1
ONNX_OPSET = 17
ONNX_RUNTIME_VERSION = "1.28.0"
WEEK52_HIGH_TRADING_SESSIONS = 252
FEATURE_FIELDS = (
    ("momentumPercent", "percentage_points", False),
    ("averageVolume", "shares", False),
    ("volumeTrendPercent", "percentage_points", False),
    ("volatilityPercent", "percentage_points", False),
    ("isAboveSma5", "boolean", False),
    ("rsi", "index", True),
    ("atr", "price_per_share", True),
    ("week52High", "price_per_share", True),
    ("distanceFromWeek52HighPercent", "percentage_points", True),
    ("relativeStrengthPercent", "percentage_points", True),
)
DEFAULT_TRAIN_FRACTION = 0.6
DEFAULT_VALIDATION_FRACTION = 0.2
SEMVER = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
LOCK_PATH = Path(__file__).with_name("requirements.lock")
PYTHON_VERSION_PATH = Path(__file__).with_name(".python-version")
FLOAT32_MAX = float(np.finfo(np.float32).max)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _validate_environment() -> bytes:
    expected_python = PYTHON_VERSION_PATH.read_text(encoding="utf-8").strip()
    actual_python = platform.python_version()
    if actual_python != expected_python:
        raise ValueError(f"Training requires Python {expected_python}; found {actual_python}.")
    lock_bytes = LOCK_PATH.read_bytes()
    for requirement in lock_bytes.decode("utf-8").splitlines():
        name, expected_version = requirement.split("==", maxsplit=1)
        try:
            actual_version = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError as exc:
            raise ValueError(
                f"Training dependency {name} is missing; install requirements.lock."
            ) from exc
        if actual_version != expected_version:
            raise ValueError(
                f"Training requires {name}=={expected_version}; found {actual_version}."
            )
    return lock_bytes


def _parse_date(value: Any, field: str, row_number: int) -> date:
    if not isinstance(value, str):
        raise ValueError(f"Row {row_number}: {field} must be an ISO yyyy-MM-dd date.")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"Row {row_number}: {field} must be an ISO yyyy-MM-dd date.") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"Row {row_number}: {field} must be an ISO yyyy-MM-dd date.")
    return parsed


def _finite_number(value: Any, field: str, row_number: int) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Row {row_number}: feature '{field}' must be a finite JSON number or null.")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"Row {row_number}: feature '{field}' must be finite.")
    if abs(result) > FLOAT32_MAX:
        raise ValueError(f"Row {row_number}: feature '{field}' cannot be represented as float32.")
    return result


def load_dataset(path: Path) -> tuple[dict[str, Any], bytes]:
    try:
        source = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"Cannot read dataset '{path}': {exc}") from exc
    try:
        dataset = json.loads(source)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Dataset '{path}' is not valid UTF-8 JSON: {exc}") from exc
    _validate_dataset(dataset)
    return dataset, source


def _validate_dataset(dataset: Any) -> None:
    if (
        not isinstance(dataset, dict)
        or type(dataset.get("schemaVersion")) is not int
        or dataset.get("schemaVersion") != DATASET_SCHEMA_VERSION
    ):
        raise ValueError("Unsupported dataset schema; expected top-level schemaVersion 1.")
    if not isinstance(dataset.get("query"), dict):
        raise ValueError("Dataset must contain a query object for reproducible provenance.")
    if dataset["query"].get("includeStrategyMetadata") is not True:
        raise ValueError(
            "Dataset query must include strategy metadata; export with IncludeStrategyMetadata=true."
        )
    if dataset["query"].get("backtestRunId") is not None:
        raise ValueError(
            "Backtest history policy cannot be established from schema-v1 exports: "
            "the fixed historical start is not recorded. Export non-backtest snapshots."
        )
    if not isinstance(dataset.get("rows"), list) or not dataset["rows"]:
        raise ValueError("Dataset rows are empty; export a non-empty version-1 training dataset.")


def prepare_rows(dataset: dict[str, Any]) -> list[dict[str, Any]]:
    _validate_dataset(dataset)
    rows: list[dict[str, Any]] = []
    strategies: set[str] = set()
    configurations: set[bytes] = set()
    horizons: set[int] = set()
    benchmarks: set[str] = set()
    relative_strength_benchmarks: set[str] = set()

    for row_number, row in enumerate(dataset["rows"], start=1):
        if not isinstance(row, dict):
            raise ValueError(f"Row {row_number}: expected a JSON object.")
        if "backtestRunId" not in row or row["backtestRunId"] is not None:
            raise ValueError(
                f"Row {row_number}: history policy cannot be established; "
                "backtestRunId must be explicitly null for non-backtest snapshots. "
                "Schema-v1 backtest exports do not record the fixed historical start."
            )
        if (
            type(row.get("featureSchemaVersion")) is not int
            or row.get("featureSchemaVersion") != FEATURE_SCHEMA_VERSION
        ):
            raise ValueError(f"Row {row_number}: unsupported featureSchemaVersion; expected 1.")
        analysis_date = _parse_date(row.get("analysisDate"), "analysisDate", row_number)
        outcome_date = _parse_date(row.get("outcomeDate"), "outcomeDate", row_number)
        if outcome_date <= analysis_date:
            raise ValueError(f"Row {row_number}: outcomeDate must be after analysisDate.")
        symbol = row.get("symbol")
        strategy_id = row.get("strategyId")
        if not isinstance(symbol, str) or not symbol.strip():
            raise ValueError(f"Row {row_number}: symbol must be a non-empty string.")
        if not isinstance(strategy_id, str) or not strategy_id.strip():
            raise ValueError(f"Row {row_number}: strategyId must be a non-empty string.")
        snapshot_id = row.get("featureSnapshotId")
        label_id = row.get("futureOutcomeLabelId")
        if type(snapshot_id) is not int or snapshot_id <= 0:
            raise ValueError(f"Row {row_number}: featureSnapshotId must be a positive integer.")
        if type(label_id) is not int or label_id <= 0:
            raise ValueError(f"Row {row_number}: futureOutcomeLabelId must be a positive integer.")
        strategies.add(strategy_id)

        strategy_configuration = row.get("strategyConfigurationJson")
        if not isinstance(strategy_configuration, str) or not strategy_configuration.strip():
            raise ValueError(
                f"Row {row_number}: strategyConfigurationJson is required; export with "
                "IncludeStrategyMetadata=true."
            )
        try:
            parsed_configuration = json.loads(strategy_configuration)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Row {row_number}: strategyConfigurationJson is invalid JSON.") from exc
        if not isinstance(parsed_configuration, dict):
            raise ValueError(f"Row {row_number}: strategyConfigurationJson must contain an object.")
        configurations.add(_canonical_json(parsed_configuration))

        horizon = row.get("horizonTradingDays")
        if isinstance(horizon, bool) or not isinstance(horizon, int) or horizon <= 0:
            raise ValueError(f"Row {row_number}: horizonTradingDays must be a positive integer.")
        horizons.add(horizon)
        benchmark = row.get("benchmarkSymbol")
        if not isinstance(benchmark, str) or not benchmark.strip():
            raise ValueError(f"Row {row_number}: benchmarkSymbol must be a non-empty string.")
        benchmarks.add(benchmark)

        features = row.get("features")
        if not isinstance(features, dict):
            raise ValueError(f"Row {row_number}: features must be an object.")
        if (
            features.get("symbol") != symbol
            or features.get("analysisDate") != analysis_date.isoformat()
        ):
            raise ValueError(
                f"Row {row_number}: feature identity must match the row symbol and analysisDate."
            )
        relative_benchmark = features.get("relativeStrengthBenchmarkSymbol")
        if relative_benchmark is not None:
            if not isinstance(relative_benchmark, str) or not relative_benchmark.strip():
                raise ValueError(f"Row {row_number}: relativeStrengthBenchmarkSymbol must be a string or null.")
            relative_strength_benchmarks.add(relative_benchmark)
        if features.get("relativeStrengthPercent") is not None and relative_benchmark is None:
            raise ValueError(
                f"Row {row_number}: a relative-strength value requires its benchmark identity."
            )

        values: list[float] = []
        for field, _, optional in FEATURE_FIELDS:
            value = features.get(field)
            if field == "isAboveSma5":
                if not isinstance(value, bool):
                    raise ValueError(f"Row {row_number}: feature '{field}' must be a boolean.")
                values.append(float(value))
                continue
            number = _finite_number(value, field, row_number)
            if number is None and not optional:
                raise ValueError(f"Row {row_number}: required feature '{field}' must not be null.")
            values.append(float("nan") if number is None else number)

        target = _finite_number(row.get("returnPercent"), "returnPercent", row_number)
        if target is None:
            raise ValueError(f"Row {row_number}: returnPercent must not be null.")
        rows.append(
            {
                "analysisDate": analysis_date,
                "outcomeDate": outcome_date,
                "symbol": symbol,
                "strategyId": strategy_id,
                "snapshotId": snapshot_id,
                "features": values,
                "target": int(target > 0),
            }
        )

    if len(strategies) != 1:
        raise ValueError("Dataset must contain rows for exactly one strategyId.")
    if len(configurations) != 1:
        raise ValueError("Dataset must contain one consistent strategy configuration.")
    if len(horizons) != 1:
        raise ValueError("Dataset must contain rows for exactly one label horizon.")
    if len(benchmarks) != 1:
        raise ValueError("Dataset must contain rows for exactly one target benchmark.")
    if len(relative_strength_benchmarks) > 1:
        raise ValueError("Dataset rows must use one relative-strength benchmark policy.")

    query = dataset["query"]
    query_horizon = query.get("horizonTradingDays")
    if query_horizon is not None and query_horizon not in horizons:
        raise ValueError("Dataset query horizon does not match its rows.")
    query_benchmark = query.get("benchmarkSymbol")
    if query_benchmark is not None and query_benchmark not in benchmarks:
        raise ValueError("Dataset query benchmark does not match its rows.")
    query_strategy = query.get("strategyId")
    if query_strategy is not None and query_strategy not in strategies:
        raise ValueError("Dataset query strategyId does not match its rows.")

    rows.sort(
        key=lambda row: (
            row["analysisDate"],
            row["symbol"],
            row["strategyId"],
            row["snapshotId"],
        )
    )
    return rows


def chronological_split(
    rows: list[dict[str, Any]],
    train_fraction: float = DEFAULT_TRAIN_FRACTION,
    validation_fraction: float = DEFAULT_VALIDATION_FRACTION,
) -> dict[str, Any]:
    if not 0 < train_fraction < 1 or not 0 < validation_fraction < 1:
        raise ValueError("Training and validation fractions must each be between 0 and 1.")
    if train_fraction + validation_fraction >= 1:
        raise ValueError("Training and validation fractions must sum to less than 1.")
    dates = sorted({row["analysisDate"] for row in rows})
    if len(dates) < 5:
        raise ValueError(
            f"Insufficient date coverage: at least five distinct analysis dates are required; found {len(dates)}."
        )

    train_end = max(1, int(len(dates) * train_fraction))
    validation_end = train_end + max(1, int(len(dates) * validation_fraction))
    if validation_end >= len(dates):
        raise ValueError("Insufficient date coverage for non-empty train, validation, and test partitions.")

    validation_start = dates[train_end]
    test_start = dates[validation_end]
    training_cutoff = validation_start - timedelta(days=1)
    validation_cutoff = test_start - timedelta(days=1)
    training_dates = set(dates[:train_end])
    validation_dates = set(dates[train_end:validation_end])
    test_dates = set(dates[validation_end:])

    training = [
        row for row in rows
        if row["analysisDate"] in training_dates and row["outcomeDate"] <= training_cutoff
    ]
    validation = [
        row for row in rows
        if row["analysisDate"] in validation_dates and row["outcomeDate"] <= validation_cutoff
    ]
    test = [row for row in rows if row["analysisDate"] in test_dates]
    if not training:
        raise ValueError("Training partition is empty after purging labels that cross the training cutoff.")
    if not validation:
        raise ValueError("Validation partition is empty after purging labels that cross its cutoff.")
    if not test:
        raise ValueError("Test partition is empty; provide more distinct analysis dates.")

    labels = {row["target"] for row in training}
    if labels != {0, 1}:
        raise ValueError("Training partition must contain both positive and non-positive return labels.")
    return {
        "training": training,
        "validation": validation,
        "test": test,
        "training_cutoff": training_cutoff,
        "validation_cutoff": validation_cutoff,
        "training_dates": sorted(training_dates),
        "validation_dates": sorted(validation_dates),
        "test_dates": sorted(test_dates),
    }


def fit_pipeline(split: dict[str, Any], seed: int = 0) -> Pipeline:
    features = np.asarray([row["features"] for row in split["training"]], dtype=np.float32)
    labels = np.asarray([row["target"] for row in split["training"]], dtype=np.int64)
    if np.any(np.all(np.isnan(features), axis=0)):
        empty_features = [
            FEATURE_FIELDS[index][0]
            for index, empty in enumerate(np.all(np.isnan(features), axis=0))
            if empty
        ]
        raise ValueError(
            "Training partition has no values for predictor(s): "
            + ", ".join(empty_features)
            + ". Export sufficient training coverage for every predictor."
        )
    pipeline = Pipeline(
        [
            ("imputer", SimpleImputer(strategy="median")),
            ("scaler", StandardScaler()),
            (
                "classifier",
                LogisticRegression(solver="liblinear", max_iter=1000, random_state=seed),
            ),
        ]
    )
    pipeline.fit(features, labels)
    return pipeline


def _manifest_features() -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "type": "boolean" if name == "isAboveSma5" else "float32",
            "unit": unit,
            "missingPolicy": (
                "not-applicable"
                if name == "isAboveSma5" or not optional
                else "training-partition-median"
            ),
            "decimalConversion": (
                "boolean-to-0-or-1-float32"
                if name == "isAboveSma5"
                else "decimal-to-float32"
            ),
            "preprocessing": "training-fitted median imputation then standard scaling"
            if optional
            else "standard scaling fitted on training partition",
        }
        for name, unit, optional in FEATURE_FIELDS
    ]


def train(
    dataset: dict[str, Any],
    dataset_source: bytes,
    output_dir: Path,
    *,
    model_id: str,
    model_version: str,
    source_data_vintage: str,
    seed: int,
    train_fraction: float,
    validation_fraction: float,
) -> dict[str, Any]:
    if not isinstance(model_id, str) or not model_id.strip():
        raise ValueError("model-id must not be empty.")
    if not isinstance(model_version, str) or not SEMVER.fullmatch(model_version):
        raise ValueError("model-version must be a semantic version such as 1.0.0.")
    if not isinstance(source_data_vintage, str) or not source_data_vintage.strip():
        raise ValueError("source-data-vintage must not be empty.")
    if type(seed) is not int or seed < 0:
        raise ValueError("seed must be a non-negative integer.")
    if not isinstance(dataset_source, bytes):
        raise ValueError("dataset_source must contain the exported dataset bytes.")
    try:
        source_dataset = json.loads(dataset_source)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("dataset_source must contain valid UTF-8 dataset JSON.") from exc
    if source_dataset != dataset:
        raise ValueError("dataset_source does not match the dataset being trained.")

    lock_bytes = _validate_environment()
    rows = prepare_rows(dataset)
    split = chronological_split(rows, train_fraction, validation_fraction)
    pipeline = fit_pipeline(split, seed)
    converted = convert_sklearn(
        pipeline,
        initial_types=[("features", FloatTensorType([None, len(FEATURE_FIELDS)]))],
        target_opset=ONNX_OPSET,
        options={id(pipeline.named_steps["classifier"]): {"zipmap": False}},
    )
    converted.graph.name = f"{model_id}-{model_version}"
    converted.metadata_props.add(key="model_id", value=model_id)
    converted.metadata_props.add(key="model_version", value=model_version)
    onnx.checker.check_model(converted)
    model_bytes = converted.SerializeToString()

    strategy_configuration = json.loads(dataset["rows"][0]["strategyConfigurationJson"])
    config_values = {key.casefold(): value for key, value in strategy_configuration.items()}
    lookback_days = config_values.get("lookbackdays")
    if type(lookback_days) is not int or lookback_days <= 0:
        raise ValueError(
            "Strategy configuration must contain a positive LookbackDays value for feature provenance."
        )
    configured_relative_benchmark = config_values.get("relativestrengthbenchmarksymbol")
    if not isinstance(configured_relative_benchmark, str) or not configured_relative_benchmark.strip():
        raise ValueError(
            "Strategy configuration must contain RelativeStrengthBenchmarkSymbol for feature provenance."
        )
    if relative_strength_benchmarks := {
        row["features"].get("relativeStrengthBenchmarkSymbol")
        for row in dataset["rows"]
        if row["features"].get("relativeStrengthBenchmarkSymbol") is not None
    }:
        if (
            len(relative_strength_benchmarks) != 1
            or next(iter(relative_strength_benchmarks)).casefold()
            != configured_relative_benchmark.casefold()
        ):
            raise ValueError(
                "Feature relative-strength benchmark does not match the strategy configuration."
            )
    query = dataset["query"]
    horizon = dataset["rows"][0]["horizonTradingDays"]
    benchmark = dataset["rows"][0]["benchmarkSymbol"]
    relative_strength_benchmark = next(
        (
            row["features"].get("relativeStrengthBenchmarkSymbol")
            for row in dataset["rows"]
            if row["features"].get("relativeStrengthBenchmarkSymbol") is not None
        ),
        None,
    )
    manifest = {
        "manifestVersion": MANIFEST_VERSION,
        "modelId": model_id,
        "modelVersion": model_version,
        "artifactFormat": "onnx",
        "modelFile": "model.onnx",
        "modelSha256": _sha256(model_bytes),
        "onnxOpset": ONNX_OPSET,
        "onnxRuntimeVersion": ONNX_RUNTIME_VERSION,
        "featureSchemaVersion": FEATURE_SCHEMA_VERSION,
        "inputs": _manifest_features(),
        "featureGenerationPolicy": {
            "strategyId": dataset["rows"][0]["strategyId"],
            "strategyConfigurationSha256": _sha256(_canonical_json(strategy_configuration)),
            "lookbackDays": lookback_days,
            "historyWindow": {
                "mode": "rolling-calendar-days",
                "snapshotContext": "non-backtest",
                "startBoundary": "analysisDate - lookbackDays (inclusive)",
                "endBoundary": "analysisDate (inclusive)",
            },
            "week52HighTradingSessions": WEEK52_HIGH_TRADING_SESSIONS,
            "configuredRelativeStrengthBenchmarkSymbol": configured_relative_benchmark,
            "relativeStrengthBenchmarkSymbol": relative_strength_benchmark,
        },
        "target": {
            "name": "positive-stock-return",
            "transformation": "returnPercent > 0 maps to 1; returnPercent <= 0 maps to 0",
            "horizonTradingDays": horizon,
            "benchmarkSymbol": benchmark,
        },
        "dataset": {
            "schemaVersion": dataset["schemaVersion"],
            "query": query,
            "sha256": _sha256(_canonical_json(dataset)),
            "exportedFileSha256": _sha256(dataset_source),
            "sourceDataVintage": source_data_vintage,
            "rowCount": len(rows),
        },
        "splits": {
            "trainingCutoff": split["training_cutoff"].isoformat(),
            "validationOutcomeCutoff": split["validation_cutoff"].isoformat(),
            "finalModelFreezeBoundary": split["validation_cutoff"].isoformat(),
            "trainingAnalysisDateRange": [
                split["training_dates"][0].isoformat(),
                split["training_dates"][-1].isoformat(),
            ],
            "validationAnalysisDateRange": [
                split["validation_dates"][0].isoformat(),
                split["validation_dates"][-1].isoformat(),
            ],
            "testAnalysisDateRange": [
                split["test_dates"][0].isoformat(),
                split["test_dates"][-1].isoformat(),
            ],
            "trainingRows": len(split["training"]),
            "validationRows": len(split["validation"]),
            "testRows": len(split["test"]),
            "purgeRule": "exclude rows whose outcomeDate is after the day before the next partition begins",
        },
        "training": {
            "pythonVersion": platform.python_version(),
            "scikitLearnVersion": sklearn.__version__,
            "exporter": "skl2onnx",
            "exporterVersion": __import__("skl2onnx").__version__,
            "estimator": "LogisticRegression",
            "solver": "liblinear",
            "maxIterations": 1000,
            "seed": seed,
            "trainFraction": train_fraction,
            "validationFraction": validation_fraction,
            "preprocessing": [
                "Quantize predictors to float32 before fitting, matching the ONNX input",
                "SimpleImputer(strategy=median), fitted on training partition",
                "StandardScaler, fitted on training partition",
            ],
            "preprocessingEmbeddedInOnnx": True,
            "dependencyLockFile": "requirements.lock",
            "dependencyLockSha256": _sha256(lock_bytes),
        },
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")

    output_dir.mkdir(parents=True, exist_ok=True)
    if not output_dir.is_dir():
        raise ValueError(f"Output path '{output_dir}' is not a directory.")
    with tempfile.TemporaryDirectory(dir=output_dir) as temporary:
        temporary_dir = Path(temporary)
        (temporary_dir / "model.onnx").write_bytes(model_bytes)
        (temporary_dir / "manifest.json").write_bytes(manifest_bytes)
        shutil.copyfile(LOCK_PATH, temporary_dir / "requirements.lock")
        for filename in ("model.onnx", "requirements.lock", "manifest.json"):
            (temporary_dir / filename).replace(output_dir / filename)
    return manifest


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Train a versioned ONNX model offline from a version-1 exported dataset."
    )
    parser.add_argument("--dataset", required=True, type=Path, help="Version-1 dataset JSON from the existing exporter.")
    parser.add_argument("--output-dir", required=True, type=Path, help="Local output directory for the model bundle.")
    parser.add_argument("--model-id", required=True, help="Stable identifier for this model.")
    parser.add_argument("--model-version", required=True, help="Semantic model version.")
    parser.add_argument(
        "--source-data-vintage",
        required=True,
        help="Human-readable immutable source-data snapshot identifier.",
    )
    parser.add_argument("--seed", type=int, default=0, help="Recorded deterministic estimator seed (default: 0).")
    parser.add_argument("--train-fraction", type=float, default=DEFAULT_TRAIN_FRACTION)
    parser.add_argument("--validation-fraction", type=float, default=DEFAULT_VALIDATION_FRACTION)
    return parser.parse_args()


def main() -> int:
    args = _arguments()
    try:
        dataset, source = load_dataset(args.dataset)
        manifest = train(
            dataset,
            source,
            args.output_dir,
            model_id=args.model_id,
            model_version=args.model_version,
            source_data_vintage=args.source_data_vintage,
            seed=args.seed,
            train_fraction=args.train_fraction,
            validation_fraction=args.validation_fraction,
        )
    except (OSError, ValueError, TypeError) as exc:
        print(f"Training failed: {exc}", file=sys.stderr)
        return 2
    print(
        f"Created {manifest['modelId']} {manifest['modelVersion']} "
        f"({manifest['splits']['trainingRows']} training rows, "
        f"{manifest['splits']['validationRows']} validation rows, "
        f"{manifest['splits']['testRows']} test rows) at {args.output_dir}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

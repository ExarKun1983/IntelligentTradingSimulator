import importlib.util
import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import onnx
from onnx.reference import ReferenceEvaluator


MODULE_PATH = Path(__file__).with_name("train.py")
SPEC = importlib.util.spec_from_file_location("model_training", MODULE_PATH)
training = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(training)


def make_dataset(days=15, outcome_offset=1):
    rows = []
    start = date(2025, 1, 1)
    for day_index in range(days):
        analysis_date = start + timedelta(days=day_index)
        for symbol_index, symbol in enumerate(("AAA", "BBB")):
            sign = 1 if (day_index + symbol_index) % 2 else -1
            features = {
                "symbol": symbol,
                "analysisDate": analysis_date.isoformat(),
                "momentumPercent": float(day_index + symbol_index + 1),
                "averageVolume": float(1000 + day_index * 10 + symbol_index),
                "volumeTrendPercent": float(day_index - symbol_index),
                "volatilityPercent": float(day_index + 2),
                "isAboveSma5": bool(day_index % 2),
                "rsi": None if day_index == 0 else float(30 + day_index),
                "atr": float(day_index + 1),
                "week52High": float(day_index + 20),
                "distanceFromWeek52HighPercent": float(-day_index),
                "relativeStrengthBenchmarkSymbol": "SPY",
                "relativeStrengthPercent": float(sign * (day_index + 1)),
                "fundamentals": {"revenueGrowthPercent": 1000000.0},
            }
            rows.append(
                {
                    "featureSnapshotId": day_index * 2 + symbol_index + 1,
                    "featureSchemaVersion": 1,
                    "futureOutcomeLabelId": day_index * 2 + symbol_index + 1,
                    "symbol": symbol,
                    "analysisDate": analysis_date.isoformat(),
                    "strategyId": "strategy-a",
                    "backtestRunId": None,
                    "strategyConfigurationJson": (
                        '{"Id":"strategy-a","LookbackDays":30,'
                        '"RelativeStrengthBenchmarkSymbol":"SPY"}'
                    ),
                    "features": features,
                    "horizonTradingDays": 1,
                    "outcomeDate": (analysis_date + timedelta(days=outcome_offset)).isoformat(),
                    "returnPercent": float(sign * (day_index + 1)),
                    "benchmarkSymbol": "SPY",
                    "benchmarkReturnPercent": 0.5,
                    "relativeReturnPercent": float(sign * (day_index + 1) - 0.5),
                    "outperformedBenchmark": sign > 0,
                }
            )
            if day_index == 0 and symbol == "AAA":
                duplicate = dict(rows[-1])
                duplicate["featureSnapshotId"] = 10001
                rows.append(duplicate)
    return {
        "schemaVersion": 1,
        "query": {
            "from": start.isoformat(),
            "to": (start + timedelta(days=days - 1)).isoformat(),
            "strategyId": "strategy-a",
            "horizonTradingDays": 1,
            "benchmarkSymbol": "SPY",
            "includeStrategyMetadata": True,
        },
        "rows": rows,
    }


class OfflineTrainingTests(unittest.TestCase):
    def test_semver_accepts_full_grammar_and_rejects_invalid_identifiers(self):
        valid = (
            "0.0.0", "1.0.0", "1.0.0-alpha.0", "1.0.0-0",
            "1.0.0-01a", "1.0.0--", "1.0.0+build.1",
            "1.0.0-alpha.1+build.01",
        )
        invalid = (
            "01.0.0", "1.01.0", "1.0.01", "1.0", "v1.0.0",
            "1.0.0-01", "1.0.0-alpha.01", "1.0.0-..", "1.0.0-alpha.",
            "1.0.0+", "1.0.0+build..1", "1.0.0+build_1",
            "1.0.0\n", "١.0.0",
        )
        for version in valid:
            with self.subTest(version=version):
                self.assertIsNotNone(training.SEMVER.fullmatch(version))
        for version in invalid:
            with self.subTest(version=version):
                self.assertIsNone(training.SEMVER.fullmatch(version))

    def test_backtest_and_unknown_history_contexts_are_rejected_for_every_row(self):
        for context in (1, 2, 0, False, "unknown"):
            dataset = make_dataset()
            dataset["rows"][-1]["backtestRunId"] = context
            with self.subTest(context=context):
                with self.assertRaisesRegex(ValueError, "history policy cannot be established"):
                    training.prepare_rows(dataset)

        dataset = make_dataset()
        del dataset["rows"][0]["backtestRunId"]
        with self.assertRaisesRegex(ValueError, "explicitly null"):
            training.prepare_rows(dataset)

        dataset = make_dataset()
        dataset["query"]["backtestRunId"] = 1
        with self.assertRaisesRegex(ValueError, "fixed historical start"):
            training.prepare_rows(dataset)

    def test_large_closely_spaced_features_match_exported_predictions(self):
        dataset = make_dataset()
        for row in dataset["rows"]:
            for field, _, _ in training.FEATURE_FIELDS:
                row["features"][field] = False if field == "isAboveSma5" else 1.0
            row["features"]["averageVolume"] = (
                100_000_001.0 if row["returnPercent"] <= 0 else 100_000_002.0
            )
        split = training.chronological_split(training.prepare_rows(dataset))
        pipeline = training.fit_pipeline(split)
        self.assertEqual(100_000_000.0, pipeline.named_steps["scaler"].mean_[1])
        self.assertEqual(0.0, pipeline.named_steps["scaler"].var_[1])

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            training.train(
                dataset, json.dumps(dataset).encode(), output,
                model_id="float32-parity", model_version="1.0.0+build.1",
                source_data_vintage="fixture-v1", seed=0,
                train_fraction=0.6, validation_fraction=0.2,
            )
            evaluator = ReferenceEvaluator(onnx.load(output / "model.onnx"))
            for partition in ("training", "validation", "test"):
                features = np.asarray(
                    [row["features"] for row in split[partition]], dtype=np.float32
                )
                labels, probabilities = evaluator.run(None, {"features": features})
                np.testing.assert_array_equal(pipeline.predict(features), labels)
                np.testing.assert_allclose(
                    pipeline.predict_proba(features), probabilities, rtol=1e-6, atol=1e-6
                )

    def test_varying_features_and_missing_values_match_exported_predictions(self):
        dataset = make_dataset()
        for row in dataset["rows"]:
            if row["symbol"] == "BBB" and row["analysisDate"] in (
                "2025-01-02", "2025-01-10", "2025-01-13"
            ):
                row["features"]["relativeStrengthPercent"] = None
            if row["symbol"] == "AAA" and row["analysisDate"] in (
                "2025-01-10", "2025-01-13"
            ):
                row["features"]["rsi"] = None

        split = training.chronological_split(training.prepare_rows(dataset))
        pipeline = training.fit_pipeline(split)
        self.assertTrue(np.all(pipeline.named_steps["scaler"].var_ > 0))
        self.assertNotEqual(0.0, pipeline.named_steps["classifier"].coef_[0, 9])

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            training.train(
                dataset, json.dumps(dataset).encode(), output,
                model_id="preprocessing-parity", model_version="1.0.0",
                source_data_vintage="fixture-v1", seed=0,
                train_fraction=0.6, validation_fraction=0.2,
            )
            evaluator = ReferenceEvaluator(onnx.load(output / "model.onnx"))
            for partition in ("training", "validation", "test"):
                with self.subTest(partition=partition):
                    features = np.asarray(
                        [row["features"] for row in split[partition]], dtype=np.float32
                    )
                    self.assertTrue(np.isnan(features[:, 5]).any())
                    self.assertTrue(np.isnan(features[:, 9]).any())
                    labels, probabilities = evaluator.run(None, {"features": features})
                    np.testing.assert_array_equal(pipeline.predict(features), labels)
                    np.testing.assert_allclose(
                        pipeline.predict_proba(features), probabilities, rtol=1e-6, atol=1e-6
                    )

    def test_chronological_split_purges_cross_boundary_outcomes_and_keeps_date_cohorts(self):
        dataset = make_dataset(outcome_offset=2)
        rows = training.prepare_rows(dataset)
        split = training.chronological_split(rows)
        validation_start = split["validation_dates"][0]
        test_start = split["test_dates"][0]

        self.assertTrue(all(row["outcomeDate"] <= split["training_cutoff"] for row in split["training"]))
        self.assertTrue(all(row["analysisDate"] < validation_start for row in split["training"]))
        self.assertTrue(all(row["analysisDate"] >= validation_start for row in split["validation"]))
        self.assertTrue(all(row["outcomeDate"] <= split["validation_cutoff"] for row in split["validation"]))
        self.assertTrue(all(row["analysisDate"] >= test_start for row in split["test"]))
        for partition in (split["training"], split["validation"], split["test"]):
            dates = {row["analysisDate"] for row in partition}
            for analysis_date in dates:
                symbols = [row["symbol"] for row in partition if row["analysisDate"] == analysis_date]
                expected_count = sum(row["analysisDate"] == analysis_date for row in rows)
                self.assertEqual(expected_count, len(symbols))
                self.assertEqual({"AAA", "BBB"}, set(symbols))

    def test_validation_and_test_rows_do_not_fit_preprocessing(self):
        rows = training.prepare_rows(make_dataset())
        split = training.chronological_split(rows)
        training_values = np.asarray([row["features"][0] for row in split["training"]])
        expected_median = float(np.median(training_values))
        for partition_name in ("validation", "test"):
            for row in split[partition_name]:
                row["features"][0] = 1_000_000_000.0
        pipeline = training.fit_pipeline(split)

        self.assertEqual(expected_median, pipeline.named_steps["imputer"].statistics_[0])

    def test_features_use_only_explicit_allowlist_not_labels_or_metadata(self):
        dataset = make_dataset()
        dataset["rows"][0]["returnPercent"] = 1_000_000_000
        dataset["rows"][0]["relativeReturnPercent"] = -1_000_000_000
        dataset["rows"][0]["outperformedBenchmark"] = True
        row = training.prepare_rows(dataset)[0]

        self.assertEqual(
            [field[0] for field in training.FEATURE_FIELDS],
            [
                "momentumPercent",
                "averageVolume",
                "volumeTrendPercent",
                "volatilityPercent",
                "isAboveSma5",
                "rsi",
                "atr",
                "week52High",
                "distanceFromWeek52HighPercent",
                "relativeStrengthPercent",
            ],
        )
        self.assertEqual(len(row["features"]), len(training.FEATURE_FIELDS))
        self.assertNotIn(1_000_000_000, row["features"])
        self.assertNotIn("fundamentals", [field[0] for field in training.FEATURE_FIELDS])
        self.assertNotIn("score", [field[0] for field in training.FEATURE_FIELDS])

    def test_repeated_training_produces_equivalent_bundle_and_provenance(self):
        dataset = make_dataset()
        source = json.dumps(dataset).encode()
        with tempfile.TemporaryDirectory() as temporary:
            first = Path(temporary) / "first"
            second = Path(temporary) / "second"
            arguments = {
                "model_id": "test-model",
                "model_version": "1.0.0",
                "source_data_vintage": "fixture-v1",
                "seed": 42,
                "train_fraction": 0.6,
                "validation_fraction": 0.2,
            }
            first_manifest = training.train(dataset, source, first, **arguments)
            second_manifest = training.train(dataset, source, second, **arguments)

            first_model = (first / "model.onnx").read_bytes()
            self.assertEqual(first_model, (second / "model.onnx").read_bytes())
            self.assertEqual(
                (first / "manifest.json").read_bytes(),
                (second / "manifest.json").read_bytes(),
            )
            self.assertEqual(first_manifest["modelSha256"], training._sha256(first_model))
            self.assertEqual(30, first_manifest["featureGenerationPolicy"]["lookbackDays"])
            self.assertEqual(
                {
                    "mode": "rolling-calendar-days",
                    "snapshotContext": "non-backtest",
                    "startBoundary": "analysisDate - lookbackDays (inclusive)",
                    "endBoundary": "analysisDate (inclusive)",
                },
                first_manifest["featureGenerationPolicy"]["historyWindow"],
            )
            self.assertEqual(
                252,
                first_manifest["featureGenerationPolicy"]["week52HighTradingSessions"],
            )
            self.assertNotIn("strategyConfiguration", first_manifest["featureGenerationPolicy"])
            self.assertEqual(
                first_manifest["training"]["dependencyLockSha256"],
                training._sha256((first / "requirements.lock").read_bytes()),
            )
            model = onnx.load(first / "model.onnx")
            onnx.checker.check_model(model)
            self.assertEqual(["features"], [value.name for value in model.graph.input])
            self.assertEqual(
                len(training.FEATURE_FIELDS),
                model.graph.input[0].type.tensor_type.shape.dim[1].dim_value,
            )
            self.assertEqual(
                [field[0] for field in training.FEATURE_FIELDS],
                [feature["name"] for feature in first_manifest["inputs"]],
            )

    def test_invalid_schema_insufficient_dates_and_empty_purged_partitions_fail(self):
        bad_schema = make_dataset()
        bad_schema["schemaVersion"] = 2
        with self.assertRaisesRegex(ValueError, "schemaVersion 1"):
            training.prepare_rows(bad_schema)

        bad_schema = make_dataset()
        bad_schema["schemaVersion"] = True
        with self.assertRaisesRegex(ValueError, "schemaVersion 1"):
            training.prepare_rows(bad_schema)

        with self.assertRaisesRegex(ValueError, "at least five distinct"):
            training.chronological_split(training.prepare_rows(make_dataset(days=4)))

        with self.assertRaisesRegex(ValueError, "Training partition is empty"):
            training.chronological_split(
                training.prepare_rows(make_dataset(days=15, outcome_offset=100))
            )
        with self.assertRaisesRegex(ValueError, "Validation partition is empty"):
            training.chronological_split(
                training.prepare_rows(make_dataset(days=5, outcome_offset=1))
            )

    def test_invalid_dates_and_feature_schema_fail_explicitly(self):
        dataset = make_dataset()
        dataset["rows"][0]["outcomeDate"] = dataset["rows"][0]["analysisDate"]
        with self.assertRaisesRegex(ValueError, "outcomeDate must be after"):
            training.prepare_rows(dataset)

        dataset = make_dataset()
        dataset["rows"][0]["featureSchemaVersion"] = 2
        with self.assertRaisesRegex(ValueError, "featureSchemaVersion"):
            training.prepare_rows(dataset)

        dataset = make_dataset()
        dataset["rows"][0]["features"]["momentumPercent"] = 1e50
        with self.assertRaisesRegex(ValueError, "cannot be represented as float32"):
            training.prepare_rows(dataset)

        dataset = make_dataset()
        dataset["rows"][0]["features"]["relativeStrengthBenchmarkSymbol"] = "QQQ"
        with self.assertRaisesRegex(ValueError, "one relative-strength benchmark"):
            training.prepare_rows(dataset)


if __name__ == "__main__":
    unittest.main()

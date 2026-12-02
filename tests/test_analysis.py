import csv
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import analyze


PROJECT = Path(__file__).resolve().parents[1]
DATA = PROJECT / "data"
BATCH_FILES = sorted(DATA.glob("batch-*.csv"))
PNG_HEADER = b"\x89PNG\r\n\x1a\n"


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.output = self.scratch / "results"

    def run_cli(self, *args):
        completed = subprocess.run(
            [sys.executable, str(PROJECT / "analyze.py"), "--output-dir", str(self.output), *map(str, args)],
            cwd=PROJECT,
            capture_output=True,
            text=True,
            timeout=45,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_rebuilds_published_results_with_disjoint_batches(self):
        self.run_cli(*BATCH_FILES, DATA / "challenge.csv")

        published = json.loads((PROJECT / "results" / "metrics.json").read_text(encoding="utf-8"))
        regenerated = json.loads((self.output / "metrics.json").read_text(encoding="utf-8"))
        self.assertEqual(regenerated["train_batches"], ["1", "2", "3", "4"])
        self.assertEqual(regenerated["test_batches"], ["5", "6"])
        self.assertEqual(regenerated["train_runs"], 64)
        self.assertEqual(regenerated["labels"], ["healthy", "delay", "loss", "bandwidth"])
        self.assertEqual(regenerated["features"], [
            "median_rtt_ms", "measured_loss_pct", "receiver_mbps", "retransmissions",
        ])
        for phase, run_count in (("heldout", 32), ("challenge", 24)):
            self.assertEqual(regenerated[phase]["runs"], run_count)
            for model in ("threshold_rule", "decision_tree"):
                with self.subTest(phase=phase, model=model):
                    actual = regenerated[phase][model]
                    expected = published[phase][model]
                    self.assertEqual(actual["confusion_matrix"], expected["confusion_matrix"])
                    self.assertAlmostEqual(actual["macro_f1"], expected["macro_f1"], places=12)
            self.assertEqual((self.output / f"{phase}_confusion.png").read_bytes()[:8], PNG_HEADER)

        with closing(sqlite3.connect(self.output / "network_lab.sqlite")) as connection:
            batches = connection.execute(
                "SELECT phase, batch_id, COUNT(*) FROM runs GROUP BY phase, batch_id"
            ).fetchall()
        self.assertCountEqual(batches, [
            ("training", "1", 16), ("training", "2", 16), ("training", "3", 16), ("training", "4", 16),
            ("heldout", "5", 16), ("heldout", "6", 16), ("challenge", "challenge", 24),
        ])
        with (self.output / "condition_summary.csv").open(newline="", encoding="utf-8") as handle:
            summary_counts = {(row["phase"], row["condition"]): int(row["run_count"]) for row in csv.DictReader(handle)}
        self.assertEqual(summary_counts, {
            (phase, condition): count
            for phase, count in (("training", 16), ("heldout", 8), ("challenge", 6))
            for condition in ("healthy", "delay", "loss", "bandwidth")
        })

    def test_renders_smoke_chart_from_collected_measurements(self):
        self.run_cli("--smoke", DATA / "smoke.csv")
        self.assertEqual((self.output / "smoke_latency.png").read_bytes()[:8], PNG_HEADER)
        self.assertFalse((self.output / "metrics.json").exists())

    def test_rejects_missing_or_duplicate_runs_before_writing_results(self):
        with self.assertRaisesRegex(ValueError, r"missing \['6'\]"):
            analyze.analyze(BATCH_FILES[:-1], self.output)
        with self.assertRaisesRegex(ValueError, "duplicate run ID"):
            analyze.analyze([*BATCH_FILES, BATCH_FILES[0]], self.output)
        self.assertFalse(self.output.exists())

    def test_rejects_an_invalid_measurement_with_its_csv_location(self):
        with BATCH_FILES[0].open(newline="", encoding="utf-8") as handle:
            row = next(csv.DictReader(handle))
        row["receiver_mbps"] = "NaN"
        invalid_csv = self.scratch / "invalid.csv"
        with invalid_csv.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(row))
            writer.writeheader()
            writer.writerow(row)

        with self.assertRaisesRegex(ValueError, r"invalid\.csv:2: settings and measurements must be finite"):
            analyze.read_batches([invalid_csv])

    def test_fixed_rule_thresholds_and_priority(self):
        smoke_sample = analyze.read_batches([DATA / "smoke.csv"])["smoke"][0]
        loss = replace(smoke_sample, measured_loss_pct=2, median_rtt_ms=15, receiver_mbps=29)
        delay = replace(loss, measured_loss_pct=1.99)
        cap = replace(delay, median_rtt_ms=14.99)
        healthy = replace(cap, receiver_mbps=30)

        self.assertEqual(analyze.predict_rule(loss), "loss")
        self.assertEqual(analyze.predict_rule(delay), "delay")
        self.assertEqual(analyze.predict_rule(cap), "bandwidth")
        self.assertEqual(analyze.predict_rule(healthy), "healthy")


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Rebuild the lab dataset, evaluate both classifiers, and render results."""

import argparse
import csv
import json
import math
import sqlite3
import tempfile
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import asdict, astuple, dataclass
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from sklearn.metrics import confusion_matrix, f1_score
from sklearn.tree import DecisionTreeClassifier

from lab import CSV_COLUMNS, scenarios_for_batch


CONDITIONS = ("healthy", "delay", "loss", "bandwidth")
DISPLAY_LABELS = ("Healthy", "Delay", "Loss", "Bandwidth")
TRAIN_BATCHES = ("1", "2", "3", "4")
TEST_BATCHES = ("5", "6")
FEATURES = ("median_rtt_ms", "measured_loss_pct", "receiver_mbps", "retransmissions")


@dataclass(frozen=True)
class Run:
    batch_id: str
    run_id: str
    condition: str
    delay_ms: float
    configured_loss_pct: float
    rate_mbps: float
    streams: int
    median_rtt_ms: float
    measured_loss_pct: float
    receiver_mbps: float
    retransmissions: int

    @property
    def settings(self):
        return (self.condition, self.delay_ms, self.configured_loss_pct, self.rate_mbps, self.streams)

    @property
    def features(self):
        return (self.median_rtt_ms, self.measured_loss_pct, self.receiver_mbps, self.retransmissions)


def parse_run(row):
    if None in row or any(value is None or not value.strip() for value in row.values()):
        raise ValueError("expected one nonempty value for each CSV column")

    run = Run(
        batch_id=row["batch_id"],
        run_id=row["run_id"],
        condition=row["condition"],
        delay_ms=float(row["delay_ms"]),
        configured_loss_pct=float(row["configured_loss_pct"]),
        rate_mbps=float(row["rate_mbps"]),
        streams=int(row["streams"]),
        median_rtt_ms=float(row["median_rtt_ms"]),
        measured_loss_pct=float(row["measured_loss_pct"]),
        receiver_mbps=float(row["receiver_mbps"]),
        retransmissions=int(row["retransmissions"]),
    )
    if not all(map(math.isfinite, (*run.settings[1:-1], *run.features[:-1]))):
        raise ValueError("settings and measurements must be finite")
    if (
        run.median_rtt_ms < 0
        or not 0 <= run.measured_loss_pct < 100
        or run.receiver_mbps <= 0
        or run.retransmissions < 0
    ):
        raise ValueError("probe measurements are out of range")
    return run


def read_batches(paths):
    batches = defaultdict(list)
    run_ids = set()
    for path in paths:
        with path.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            if tuple(reader.fieldnames or ()) != CSV_COLUMNS:
                raise ValueError(f"{path}: expected CSV columns {', '.join(CSV_COLUMNS)}")
            first_row = True
            for row in reader:
                first_row = False
                try:
                    run = parse_run(row)
                    if run.run_id in run_ids:
                        raise ValueError(f"duplicate run ID {run.run_id!r}")
                except ValueError as error:
                    raise ValueError(f"{path}:{reader.line_num}: {error}") from error
                run_ids.add(run.run_id)
                batches[run.batch_id].append(run)
            if first_row:
                raise ValueError(f"{path}: no runs")
    return batches


def validate_batch(batches, batch_id, profile):
    expected = Counter(astuple(scenario) for scenario in scenarios_for_batch(batch_id, reduced=profile == "reduced"))
    actual = Counter(run.settings for run in batches[batch_id])
    if actual != expected:
        missing = dict(expected - actual)
        extra = dict(actual - expected)
        raise ValueError(f"batch {batch_id} does not match the {profile} design: missing {missing}, extra {extra}")


def validate_experiment(batches):
    required = set(TRAIN_BATCHES + TEST_BATCHES)
    missing = required - batches.keys()
    extra = batches.keys() - required - {"challenge"}
    if missing or extra:
        raise ValueError(f"expected batches 1–6 and optional challenge: missing {sorted(missing)}, extra {sorted(extra)}")

    profile = "reduced" if len(batches["1"]) == 4 else "full"
    for batch_id in TRAIN_BATCHES + TEST_BATCHES:
        validate_batch(batches, batch_id, profile)
    if "challenge" in batches:
        validate_batch(batches, "challenge", "challenge")
    return profile


def active_rule_checks(run):
    """Yield each threshold visited by the rule, stopping at the first match."""
    checks = (
        ("loss", "measured_loss_pct", run.measured_loss_pct, 2, run.measured_loss_pct >= 2),
        ("delay", "median_rtt_ms", run.median_rtt_ms, 15, run.median_rtt_ms >= 15),
        ("bandwidth", "receiver_mbps", run.receiver_mbps, 30, run.receiver_mbps < 30),
    )
    for check in checks:
        yield check
        if check[-1]:
            break


def predict_rule(run):
    return next((label for label, _, _, _, matched in active_rule_checks(run) if matched), "healthy")


def distance_to_threshold(check):
    _, _, value, threshold, _ = check
    return abs(value - threshold) / threshold


def select_example(runs, rules, trees):
    failed = [i for i, run in enumerate(runs) if run.condition != rules[i] or run.condition != trees[i]]
    if failed:
        index = next((i for i in failed if rules[i] != trees[i]), failed[0])
        description = {"kind": "misclassification"}
    else:
        index, check = min(
            ((i, check) for i, run in enumerate(runs) for check in active_rule_checks(run)),
            key=lambda candidate: distance_to_threshold(candidate[1]),
        )
        _, feature, value, threshold, _ = check
        description = {
            "kind": "borderline",
            "threshold_feature": feature,
            "threshold_value": threshold,
            "observed_value": value,
        }
    return {**description, **asdict(runs[index]), "threshold_rule": rules[index], "decision_tree": trees[index]}


def evaluate(runs, tree):
    expected = [run.condition for run in runs]
    rules = [predict_rule(run) for run in runs]
    trees = tree.predict([run.features for run in runs]).tolist()

    metrics = {"runs": len(runs), "example": select_example(runs, rules, trees)}
    for name, predictions in (("threshold_rule", rules), ("decision_tree", trees)):
        metrics[name] = {
            "macro_f1": float(f1_score(expected, predictions, labels=CONDITIONS, average="macro", zero_division=0)),
            "confusion_matrix": confusion_matrix(expected, predictions, labels=CONDITIONS).tolist(),
        }
    return metrics


def write_dataset(directory, groups):
    with closing(sqlite3.connect(directory / "network_lab.sqlite")) as connection, connection:
        connection.execute("""
            CREATE TABLE runs (
                batch_id TEXT NOT NULL, run_id TEXT PRIMARY KEY, condition TEXT NOT NULL,
                delay_ms REAL NOT NULL, configured_loss_pct REAL NOT NULL, rate_mbps REAL NOT NULL,
                streams INTEGER NOT NULL, median_rtt_ms REAL NOT NULL, measured_loss_pct REAL NOT NULL,
                receiver_mbps REAL NOT NULL, retransmissions INTEGER NOT NULL, phase TEXT NOT NULL
            )
        """)
        connection.executemany(
            "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ((*asdict(run).values(), phase) for phase, runs in groups.items() for run in runs),
        )
        summary = connection.execute("""
            SELECT phase, condition, COUNT(*) AS run_count,
                   ROUND(AVG(median_rtt_ms), 3) AS mean_run_median_rtt_ms,
                   ROUND(AVG(measured_loss_pct), 3) AS mean_measured_loss_pct,
                   ROUND(AVG(receiver_mbps), 3) AS mean_receiver_mbps,
                   ROUND(AVG(retransmissions), 2) AS mean_retransmissions
            FROM runs
            GROUP BY phase, condition
            ORDER BY CASE phase WHEN 'training' THEN 1 WHEN 'heldout' THEN 2 ELSE 3 END, condition
        """)
        with (directory / "condition_summary.csv").open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle, lineterminator="\n")
            writer.writerow([column[0] for column in summary.description])
            writer.writerows(summary)


def save_confusions(metrics, title, destination):
    fig, axes = plt.subplots(1, 2, figsize=(10, 5), layout="constrained")
    names = (("threshold_rule", "Threshold rule"), ("decision_tree", "Depth-3 decision tree"))
    max_count = max(max(max(row) for row in metrics[name]["confusion_matrix"]) for name, _ in names)
    for ax, (name, label) in zip(axes, names):
        result = metrics[name]
        matrix = result["confusion_matrix"]
        ax.imshow(matrix, cmap="Blues", vmin=0, vmax=max_count)
        ax.set_xticks(range(4), DISPLAY_LABELS, rotation=25, ha="right")
        ax.set_yticks(range(4), DISPLAY_LABELS)
        ax.set_xlabel("Predicted condition")
        ax.set_ylabel("Actual condition")
        ax.set_title(f"{label}\nMacro F1 {result['macro_f1']:.3f}", pad=12)
        for i, row in enumerate(matrix):
            for j, count in enumerate(row):
                color = "white" if count > max_count / 2 else "#142437"
                ax.text(j, i, str(count), ha="center", va="center", color=color)
    fig.suptitle(f"{title} · {metrics['runs']} runs", fontsize=16, fontweight="bold")
    fig.savefig(destination, dpi=160)
    plt.close(fig)


def render_smoke(path, output):
    batches = read_batches([path])
    if set(batches) != {"smoke"}:
        raise ValueError("the smoke chart requires the smoke batch")
    validate_batch(batches, "smoke", "reduced")
    runs = {run.condition: run for run in batches["smoke"]}
    values = [runs["healthy"].median_rtt_ms, runs["delay"].median_rtt_ms]
    fig, ax = plt.subplots(figsize=(7.2, 3.5), layout="constrained")
    bars = ax.barh(
        ("Healthy link", f"+{runs['delay'].delay_ms:g} ms one-way delay"),
        values,
        color=("#39608c", "#147b8f"),
        height=0.52,
    )
    ax.invert_yaxis()
    ax.set_xlim(0, max(values) * 1.2 + 0.1)
    ax.bar_label(bars, [f"{value:.3f} ms" for value in values], padding=5)
    ax.set_xlabel("Median ping round-trip time (ms)")
    ax.set_title("Adding delay to a virtual link", loc="left", fontweight="bold")
    ax.spines[["top", "right", "left"]].set_visible(False)
    output.mkdir(parents=True, exist_ok=True)
    fig.savefig(output / "smoke_latency.png", dpi=160)
    plt.close(fig)


def analyze(paths, output):
    batches = read_batches(paths)
    profile = validate_experiment(batches)
    training = [run for batch in TRAIN_BATCHES for run in batches[batch]]
    heldout = [run for batch in TEST_BATCHES for run in batches[batch]]
    groups = {"training": training, "heldout": heldout}

    tree = DecisionTreeClassifier(max_depth=3, random_state=2027)
    tree.fit([run.features for run in training], [run.condition for run in training])
    report = {
        "profile": profile,
        "labels": CONDITIONS,
        "features": FEATURES,
        "train_batches": TRAIN_BATCHES,
        "test_batches": TEST_BATCHES,
        "train_runs": len(training),
        "heldout": evaluate(heldout, tree),
    }
    if "challenge" in batches:
        groups["challenge"] = batches["challenge"]
        report["challenge"] = evaluate(groups["challenge"], tree)

    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as staging:
        directory = Path(staging)
        write_dataset(directory, groups)
        (directory / "metrics.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        save_confusions(report["heldout"], "Held-out batches", directory / "heldout_confusion.png")
        if "challenge" in report:
            save_confusions(report["challenge"], "Milder conditions", directory / "challenge_confusion.png")
        for artifact in directory.iterdir():
            artifact.replace(output / artifact.name)
        if "challenge" not in report:
            (output / "challenge_confusion.png").unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csvs", nargs="*", type=Path, help="the six core batches and an optional challenge batch")
    parser.add_argument("--smoke", type=Path, help="render a latency chart from one smoke batch")
    parser.add_argument("--output-dir", type=Path, default=Path("results"))
    args = parser.parse_args()
    if bool(args.smoke) == bool(args.csvs):
        parser.error("pass either --smoke FILE or the full experiment batch CSVs")

    try:
        if args.smoke:
            render_smoke(args.smoke, args.output_dir)
        else:
            analyze(args.csvs, args.output_dir)
    except (ValueError, OSError, csv.Error, sqlite3.Error) as error:
        parser.exit(1, f"Analysis failed: {error}\n")


if __name__ == "__main__":
    main()

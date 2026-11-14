#!/usr/bin/env python3
"""Enrich a downloaded feedback manifest with training metrics (no Canvas access).

Usage: python scripts/summarize_feedback.py path/to/feedback.csv
Creates a backup on first use and a student-summary.csv alongside the manifest.
Improvement is previous loss minus current loss, or current accuracy minus
previous accuracy. Standard deviation describes the full set of epoch times.
"""
import argparse
import csv
import io
import json
import math
import shutil
import statistics
from collections import defaultdict
from pathlib import Path

METRICS = ("train_loss", "train_accuracy", "validation_loss", "validation_accuracy")
JSON_FIELDS = (
    "batch_size", "elapsed_seconds", "final_validation_accuracy",
    "final_validation_loss", "parameter_count",
)


def number(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("Non-finite metric")
    return result


def summarize_epochs(rows):
    """Summarize strictly increasing, consecutive epoch observations."""
    epochs = [number(row["epoch"]) for row in rows]
    if not epochs or any(b != a + 1 for a, b in zip(epochs, epochs[1:])):
        raise ValueError("Expected nonempty, consecutive epochs in increasing order")
    result = {"epochs_recorded": len(rows)}
    for metric in METRICS:
        values = [number(row[metric]) for row in rows]
        sign = -1 if metric.endswith("loss") else 1
        improvements = [sign * (b - a) for a, b in zip(values, values[1:])]
        best_index = values.index(min(values) if sign == -1 else max(values))
        result.update({
            f"initial_{metric}": values[0],
            f"best_{metric}": values[best_index],
            f"best_{metric}_epoch": epochs[best_index],
            f"max_epoch_improvement_{metric}": max(improvements) if improvements else "",
            f"avg_epoch_improvement_{metric}": (
                statistics.mean(improvements) if improvements else ""
            ),
        })
        if improvements:
            result[f"max_epoch_improvement_{metric}_epoch"] = epochs[
                improvements.index(max(improvements)) + 1
            ]
        else:
            result[f"max_epoch_improvement_{metric}_epoch"] = ""
    seconds = [number(row["epoch_seconds"]) for row in rows]
    if any(value < 0 for value in seconds):
        raise ValueError("Negative epoch duration")
    for name, function in (
        ("min", min), ("max", max), ("avg", statistics.mean),
        ("stddev", statistics.pstdev),
    ):
        result[f"epoch_seconds_{name}"] = function(seconds)
    return result


def write_csv(path, rows, fields):
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    temporary.replace(path)


def enrich(manifest):
    manifest = Path(manifest).resolve()
    with manifest.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        original_fields = list(reader.fieldnames or [])
        rows = list(reader)
    if not {"student_id", "path"} <= set(original_fields):
        raise ValueError("Manifest must contain student_id and path")
    students = defaultdict(list)
    for row in rows:
        students[row["student_id"]].append(row)
    summaries = []
    for student_id, entries in students.items():
        summary = {"student_id": student_id}
        notes = []
        sources = defaultdict(set)
        for row in entries:
            if row.get("status") not in (None, "", "downloaded", "skipped_existing"):
                continue
            if row["path"]:
                source = (manifest.parent / row["path"]).resolve()
                if not source.is_relative_to(manifest.parent):
                    notes.append("Skipped path outside feedback directory")
                    continue
                if source.suffix.lower() in {".csv", ".json"}:
                    sources[source.suffix.lower()].add(source)
        for extension in (".json", ".csv"):
            paths = sources[extension]
            if len(paths) != 1:
                notes.append(f"Expected one {extension} attachment; found {len(paths)}")
                continue
            source = next(iter(paths))
            summary["json_path" if extension == ".json" else "epoch_csv_path"] = str(
                source.relative_to(manifest.parent)
            )
            try:
                if extension == ".json":
                    data = json.loads(source.read_text(encoding="utf-8-sig"))
                    for field in JSON_FIELDS:
                        value = data.get(field)
                        if value is None:
                            notes.append(f"Missing {field}")
                        else:
                            number(value)
                            summary[field] = value
                    summary["run_status"] = data.get("status", "")
                else:
                    with source.open(newline="", encoding="utf-8-sig") as handle:
                        summary.update(summarize_epochs(list(csv.DictReader(handle))))
            except (OSError, ValueError, KeyError, TypeError) as exc:
                notes.append(f"{source.name}: {exc}")
        summary["analysis_notes"] = "; ".join(notes)
        summary["score"] = next(
            (row["score"] for row in entries if row.get("score", "").strip()), ""
        )
        summaries.append(summary)
    fields = list(dict.fromkeys(key for row in summaries for key in row))
    by_student = {row["student_id"]: row for row in summaries}
    for row in rows:
        row.update(by_student[row["student_id"]])
    backup = manifest.with_name(manifest.name + ".bak")
    if not backup.exists():
        shutil.copy2(manifest, backup)
    write_csv(manifest, rows, list(dict.fromkeys(original_fields + fields)))
    output = manifest.with_name("student-summary.csv")
    write_csv(output, summaries, fields)
    return summaries, output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    summaries, output = enrich(args.manifest)
    print(f"Updated {args.manifest}; wrote {len(summaries)} students to {output}")
    print(f"Students with analysis notes: {sum(bool(row['analysis_notes']) for row in summaries)}")

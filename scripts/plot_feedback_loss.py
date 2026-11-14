#!/usr/bin/env python3
"""Plot validation loss, ranked by final validation loss.

Run with: uv run --with matplotlib python scripts/plot_feedback_loss.py SUMMARY
"""
import argparse
import csv
import hashlib
import math
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.colors import Normalize
from matplotlib.cm import ScalarMappable


def plot(summary):
    summary = Path(summary).resolve()
    curves = {}
    with summary.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            source = row.get("epoch_csv_path", "").strip()
            if not source:
                continue
            student = row["student_id"].strip()
            with (summary.parent / source).open(newline="", encoding="utf-8-sig") as epochs:
                data = list(csv.DictReader(epochs))
            x = [float(item["epoch"]) for item in data]
            y = [float(item["validation_loss"]) for item in data]
            if not y or not all(math.isfinite(v) for v in x + y):
                raise ValueError(f"Invalid epoch data for student {student}")
            curves[student] = (x, y)
    labels = {student: hashlib.sha256(student.encode()).hexdigest()[:5]
              for student in curves}
    if len(set(labels.values())) != len(labels):
        raise ValueError("Hash label collision; increase the label length")
    ranked = sorted(curves.items(), key=lambda item: (item[1][1][-1], item[0]))
    if not ranked:
        raise ValueError("No epoch CSVs found")
    fig, ax = plt.subplots(figsize=(12, 7), layout="constrained")
    count = len(ranked)
    # Better gray curves are darker; worst curves are lighter.
    for rank in range(count - 1, 0, -1):
        student, (x, y) = ranked[rank]
        shade = .25 + .60 * (rank - 1) / max(count - 2, 1)
        ax.plot(x, y, color=str(shade), linewidth=1.2, alpha=.9)
    student, (x, y) = ranked[0]
    ax.plot(x, y, color="#d62728", linewidth=2.3,
            label=f"Lowest final loss: student {labels[student]} ({y[-1]:.4f})", zorder=10)
    ax.set(title=f"Validation loss over epochs — {count} students",
           xlabel="Epoch", ylabel="Validation loss")
    ax.grid(alpha=.18)
    ax.legend(frameon=False)
    if count > 1:
        from matplotlib.colors import LinearSegmentedColormap
        cmap = LinearSegmentedColormap.from_list("rank", [".25", ".85"])
        colorbar = fig.colorbar(
            ScalarMappable(norm=Normalize(2, max(count, 3)), cmap=cmap), ax=ax,
            pad=.025, fraction=.035,
        )
        colorbar.set_label("Final validation loss rank (red = 1)")
        colorbar.set_ticks([2, count] if count > 2 else [2])
    prefix = summary.parent / "validation-loss-over-epochs"
    for suffix in (".png", ".pdf"):
        fig.savefig(prefix.with_suffix(suffix), dpi=200)
    plt.close(fig)
    with prefix.with_suffix(".csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["rank", "student_hash", "final_validation_loss"])
        for rank, (student, (_, values)) in enumerate(ranked, 1):
            writer.writerow([rank, labels[student], values[-1]])
    print(f"Plotted {count} students: {prefix}.png and .pdf")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("summary", type=Path)
    plot(parser.parse_args().summary)

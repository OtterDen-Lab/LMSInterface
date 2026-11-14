#!/usr/bin/env python3
"""Upload student_id/score CSV columns as Canvas assignment points.

Defaults to a read-only preview. Blank scores are skipped; annotations are ignored.
"""
import argparse
import csv
from decimal import Decimal, InvalidOperation
from pathlib import Path

from lms_interface.canvas_interface import CanvasInterface


def load_scores(path):
    scores = {}
    with Path(path).open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if not {"student_id", "score"} <= set(reader.fieldnames or []):
            raise ValueError("CSV must contain student_id and score")
        for line, row in enumerate(reader, 2):
            raw = (row.get("score") or "").strip()
            if not raw:
                continue
            try:
                user_id = int(row["student_id"])
                score = Decimal(raw)
            except (ValueError, TypeError, InvalidOperation) as exc:
                raise ValueError(f"Invalid student ID or score on line {line}") from exc
            if user_id <= 0 or not score.is_finite() or score < 0:
                raise ValueError(f"Invalid student ID or score on line {line}")
            if user_id in scores and scores[user_id] != score:
                raise ValueError(f"Conflicting scores for student on line {line}")
            scores[user_id] = score
    if not scores:
        raise ValueError("No nonblank scores found")
    return scores


def push_grades(course, assignment_id, scores, *, push=False):
    assignment = course.get_assignment(assignment_id).assignment
    submissions = {
        submission.user_id: submission
        for submission in assignment.get_submissions()
    }
    missing = set(scores) - submissions.keys()
    if missing:
        raise ValueError(f"{len(missing)} scored students are absent from assignment")
    print(f"Assignment: {assignment.name} (ID {assignment_id})")
    print(f"Grades: {len(scores)} students; points range {min(scores.values())}–{max(scores.values())}")
    changed = 0
    for user_id, score in scores.items():
        submission = submissions[user_id]
        current = getattr(submission, "score", None)
        if current is not None and Decimal(str(current)) == score:
            continue
        if push:
            submission.edit(submission={"posted_grade": str(score)})
        changed += 1
    print(f"{'Updated' if push else 'Would update'} {changed} grades")
    return changed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_path", type=Path)
    parser.add_argument("--course-id", type=int, required=True)
    parser.add_argument("--assignment-id", type=int, required=True)
    parser.add_argument("--prod", action="store_true")
    parser.add_argument("--push", action="store_true", help="Apply the grades")
    args = parser.parse_args()
    scores = load_scores(args.csv_path)
    course = CanvasInterface(prod=args.prod).get_course(args.course_id)
    push_grades(course, args.assignment_id, scores, push=args.push)

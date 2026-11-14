import importlib.util
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

spec = importlib.util.spec_from_file_location(
    "push_feedback_grades",
    Path(__file__).resolve().parents[2] / "scripts" / "push_feedback_grades.py",
)
grades = importlib.util.module_from_spec(spec)
spec.loader.exec_module(grades)


def test_load_scores_skips_blanks_and_rejects_conflicts(tmp_path):
    source = tmp_path / "scores.csv"
    source.write_text("student_id,score,notes\n1,3,great\n2,,\n1,3.0,\n")
    assert grades.load_scores(source) == {1: Decimal("3")}
    source.write_text("student_id,score\n1,3\n1,4\n")
    with pytest.raises(ValueError, match="Conflicting"):
        grades.load_scores(source)


def test_push_only_changes_grades_and_validates_every_student_first():
    course = MagicMock()
    submission = MagicMock(user_id=1, score=0)
    assignment = course.get_assignment.return_value.assignment
    assignment.get_submissions.return_value = [submission]
    grades.push_grades(course, 10, {1: Decimal("3")})
    submission.edit.assert_not_called()
    grades.push_grades(course, 10, {1: Decimal("3")}, push=True)
    submission.edit.assert_called_once_with(submission={"posted_grade": "3"})
    submission.edit.reset_mock()
    with pytest.raises(ValueError, match="absent"):
        grades.push_grades(course, 10, {1: Decimal("3"), 2: Decimal("4")}, push=True)
    submission.edit.assert_not_called()

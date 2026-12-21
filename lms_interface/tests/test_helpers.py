from __future__ import annotations

from io import StringIO
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import requests

from lms_interface.cleanup_missing_ui import (
  AssignmentCleanupSummary,
  CleanupMissingReporter,
)
from lms_interface.cleanup import _parse_canvas_datetime, cleanup_missing_by_due_date
from lms_interface.downloads import download_assignment_submissions
from lms_interface.quiz_reports import get_quiz_results
from lms_interface.helpers import (  # legacy import path still works
  cleanup_missing_by_due_date as _legacy_cleanup,
)


@dataclass
class FakeStudent:
  user_id: int


class FakeSubmission:
  def __init__(
      self,
      *,
      workflow_state: str = "unsubmitted",
      submitted_at=None,
      late_policy_status: str | None = "none",
      grade: str | None = None,
      posted_grade: str | None = None,
      entered_grade: str | None = None,
      score=None,
      cached_due_date: str | None = None,
      due_at: str | None = None,
      submission_type: str | None = None,
      attachments: list | None = None,
      body: str | None = None,
      url: str | None = None,
      media_comment_id=None,
      missing: bool = False,
      excused: bool = False,
  ):
    self.workflow_state = workflow_state
    self.submitted_at = submitted_at
    self.late_policy_status = late_policy_status
    self.grade = grade
    self.posted_grade = posted_grade
    self.entered_grade = entered_grade
    self.score = score
    self.cached_due_date = cached_due_date
    self.due_at = due_at
    self.submission_type = submission_type
    self.attachments = attachments
    self.body = body
    self.url = url
    self.media_comment_id = media_comment_id
    self.missing = missing
    self.excused = excused
    self.edit_calls = []

  def edit(self, *, submission):
    self.edit_calls.append(submission)
    self.late_policy_status = submission.get("late_policy_status")


class FakeAssignment:
  def __init__(
      self,
      *,
      assignment_id: int,
      due_at: str | None,
      submissions_by_user: dict[int, FakeSubmission],
      published: bool = True
  ):
    self.id = assignment_id
    self.name = f"Assignment {assignment_id}"
    self.due_at = due_at
    self.published = published
    self._submissions_by_user = submissions_by_user

  def get_submission(self, user_id: int) -> FakeSubmission:
    raise AssertionError("cleanup should list submissions in bulk")

  def get_submissions(self, **kwargs) -> list[FakeSubmission]:
    self.list_calls = getattr(self, "list_calls", 0) + 1
    for user_id, submission in self._submissions_by_user.items():
      submission.user_id = user_id
    return list(self._submissions_by_user.values())


class FakeCourse:
  def __init__(self, assignments: list[FakeAssignment], students: list[FakeStudent]):
    self._assignments = assignments
    self._students = students

  def get_students(self, *, include_names: bool = False):
    return self._students

  def get_assignments(self, **kwargs):
    return self._assignments


class FakeDownloadResponse:
  def __init__(self, chunks: list[bytes]):
    self.chunks = chunks

  def raise_for_status(self):
    return None

  def iter_content(self, chunk_size: int):
    assert chunk_size == 64 * 1024
    return iter(self.chunks)


def test_download_assignment_submissions_uses_canvas_token_and_latest_attempt(
    tmp_path: Path, monkeypatch
):
  submission = SimpleNamespace(
      user_id=101,
      submission_history=[
          {"attachments": [{"filename": "old.py", "url": "https://files/old"}]},
          {"attachments": [{"filename": "answer.py", "url": "https://files/new"}]},
      ],
  )
  raw_assignment = SimpleNamespace(
      get_submissions=lambda **kwargs: [submission],
  )
  assignment = SimpleNamespace(assignment=raw_assignment)
  course = SimpleNamespace(
      get_assignment=lambda assignment_id: assignment,
      canvas_interface=SimpleNamespace(canvas_key="test-token"),
  )
  requested = []

  def fake_get(url, **kwargs):
    requested.append((url, kwargs))
    return FakeDownloadResponse([b"print(", b"'ok')"])

  monkeypatch.setattr("lms_interface.downloads.requests.get", fake_get)

  stats = download_assignment_submissions(course, 42, tmp_path)

  assert stats == {
      "submissions_checked": 1,
      "attachments_found": 1,
      "downloaded": 1,
      "skipped_existing": 0,
      "failed": 0,
  }
  assert (tmp_path / "101" / "answer.py").read_bytes() == b"print('ok')"
  assert not (tmp_path / "101" / "old.py").exists()
  assert requested == [
      ("https://files/new", {
          "headers": {"Authorization": "Bearer test-token"},
          "stream": True,
          "timeout": 30,
          "allow_redirects": True,
      })
  ]


def test_download_assignment_submissions_reports_http_failure(tmp_path: Path, monkeypatch):
  submission = SimpleNamespace(
      user_id=101,
      submission_history=[
          {"attachments": [{"filename": "answer.py", "url": "https://files/new"}]},
      ],
  )
  assignment = SimpleNamespace(
      assignment=SimpleNamespace(get_submissions=lambda **kwargs: [submission]),
  )
  course = SimpleNamespace(
      get_assignment=lambda assignment_id: assignment,
      canvas_interface=SimpleNamespace(canvas_key="test-token"),
  )

  def fake_get(url, **kwargs):
    response = SimpleNamespace(status_code=403)
    error = requests.HTTPError("403 forbidden")
    error.response = response
    raise error

  monkeypatch.setattr("lms_interface.downloads.requests.get", fake_get)

  stats = download_assignment_submissions(course, 42, tmp_path)

  assert stats["failed"] == 1
  assert stats["downloaded"] == 0


def test_parse_canvas_datetime_handles_zulu_suffix():
  parsed = _parse_canvas_datetime("2026-02-16T12:34:56Z")
  assert parsed is not None
  assert parsed.tzinfo is not None
  assert parsed.utcoffset().total_seconds() == 0


def test_cleanup_missing_marks_missing_after_due_date():
  submission = FakeSubmission(late_policy_status="none")
  assignment = FakeAssignment(
    assignment_id=1,
    due_at="2026-02-01T00:00:00+00:00",
    submissions_by_user={101: submission},
  )
  course = FakeCourse([assignment], [FakeStudent(101)])

  stats = cleanup_missing_by_due_date(
    course,
    now=datetime(2026, 2, 16, tzinfo=timezone.utc),
  )

  assert submission.edit_calls == [{"late_policy_status": "missing"}]
  assert stats["updated_to_missing"] == 1
  assert stats["updated_to_none"] == 0


def test_cleanup_missing_clears_missing_before_due_date():
  submission = FakeSubmission(late_policy_status="missing")
  assignment = FakeAssignment(
    assignment_id=2,
    due_at="2026-03-01T00:00:00+00:00",
    submissions_by_user={102: submission},
  )
  course = FakeCourse([assignment], [FakeStudent(102)])

  stats = cleanup_missing_by_due_date(
    course,
    now=datetime(2026, 2, 16, tzinfo=timezone.utc),
  )

  assert submission.edit_calls == [{"late_policy_status": "none"}]
  assert stats["updated_to_none"] == 1
  assert stats["updated_to_missing"] == 0


def test_cleanup_missing_skips_submitted_work():
  submission = FakeSubmission(
    workflow_state="graded",
    submitted_at="2026-02-10T00:00:00+00:00",
    late_policy_status="missing",
    submission_type="online_upload",
    attachments=[{"id": 1}],
  )
  assignment = FakeAssignment(
    assignment_id=3,
    due_at="2026-03-01T00:00:00+00:00",
    submissions_by_user={103: submission},
  )
  course = FakeCourse([assignment], [FakeStudent(103)])

  stats = cleanup_missing_by_due_date(
    course,
    now=datetime(2026, 2, 16, tzinfo=timezone.utc),
  )

  assert submission.edit_calls == []
  assert stats["skipped_submitted"] == 1
  assert stats["submitted_with_content"] == 1


def test_cleanup_missing_skips_rows_with_existing_grade():
  submission = FakeSubmission(
    late_policy_status="none",
    grade="A",
    posted_grade="A",
    entered_grade="A",
    score=95,
  )
  assignment = FakeAssignment(
    assignment_id=30,
    due_at="2026-02-01T00:00:00+00:00",
    submissions_by_user={1030: submission},
  )
  course = FakeCourse([assignment], [FakeStudent(1030)])

  stats = cleanup_missing_by_due_date(
    course,
    now=datetime(2026, 2, 16, tzinfo=timezone.utc),
  )

  assert submission.edit_calls == []
  assert stats["skipped_existing_grade"] == 1
  assert stats["updated_to_missing"] == 0


def test_cleanup_missing_treats_contentless_submitted_as_placeholder():
  submission = FakeSubmission(
    workflow_state="submitted",
    submitted_at="2026-02-10T00:00:00+00:00",
    late_policy_status="none",
    submission_type=None,
  )
  assignment = FakeAssignment(
    assignment_id=31,
    due_at="2026-02-01T00:00:00+00:00",
    submissions_by_user={1031: submission},
  )
  course = FakeCourse([assignment], [FakeStudent(1031)])

  stats = cleanup_missing_by_due_date(
    course,
    now=datetime(2026, 2, 16, tzinfo=timezone.utc),
  )

  assert submission.edit_calls == [{"late_policy_status": "missing"}]
  assert stats["placeholder_without_content"] == 1


def test_cleanup_missing_uses_submission_specific_due_date():
  submission = FakeSubmission(
    late_policy_status="none",
    cached_due_date="2026-02-01T00:00:00+00:00",
  )
  assignment = FakeAssignment(
    assignment_id=4,
    due_at="2026-03-01T00:00:00+00:00",
    submissions_by_user={104: submission},
  )
  course = FakeCourse([assignment], [FakeStudent(104)])

  stats = cleanup_missing_by_due_date(
    course,
    now=datetime(2026, 2, 16, tzinfo=timezone.utc),
  )

  assert submission.edit_calls == [{"late_policy_status": "missing"}]
  assert stats["updated_to_missing"] == 1


def test_cleanup_missing_dry_run_does_not_write_changes():
  submission = FakeSubmission(late_policy_status="none")
  assignment = FakeAssignment(
    assignment_id=5,
    due_at="2026-02-01T00:00:00+00:00",
    submissions_by_user={105: submission},
  )
  course = FakeCourse([assignment], [FakeStudent(105)])

  stats = cleanup_missing_by_due_date(
    course,
    dry_run=True,
    now=datetime(2026, 2, 16, tzinfo=timezone.utc),
  )

  assert submission.edit_calls == []
  assert stats["updated_to_missing"] == 1


def test_cleanup_missing_forces_none_when_missing_flag_is_stale():
  submission = FakeSubmission(
    late_policy_status="none",
    missing=True,
  )
  assignment = FakeAssignment(
    assignment_id=6,
    due_at="2026-03-01T00:00:00+00:00",
    submissions_by_user={106: submission},
  )
  course = FakeCourse([assignment], [FakeStudent(106)])

  stats = cleanup_missing_by_due_date(
    course,
    now=datetime(2026, 2, 16, tzinfo=timezone.utc),
  )

  assert submission.edit_calls == [{"late_policy_status": "none"}]
  assert stats["forced_none_due_stale_missing_flag"] == 1
  assert stats["updated_to_none"] == 1


def test_cleanup_missing_can_clear_placeholder_grade_in_dry_run():
  submission = FakeSubmission(
    late_policy_status="none",
    missing=False,
  )
  submission.grade = "incomplete"
  submission.posted_grade = "incomplete"
  submission.entered_grade = "incomplete"
  submission.score = 0
  assignment = FakeAssignment(
    assignment_id=7,
    due_at="2026-03-01T00:00:00+00:00",
    submissions_by_user={107: submission},
  )
  course = FakeCourse([assignment], [FakeStudent(107)])

  stats = cleanup_missing_by_due_date(
    course,
    clear_placeholder_grade=True,
    dry_run=True,
    now=datetime(2026, 2, 16, tzinfo=timezone.utc),
  )

  # Dry run should not write, but should classify and count.
  assert submission.edit_calls == []
  assert stats["placeholder_grade_needs_clear"] == 1
  assert stats["placeholder_grade_clear_attempted"] == 1
  assert stats["placeholder_grade_clear_succeeded"] == 1


def test_cleanup_missing_detects_placeholder_grade_without_clear_flag():
  submission = FakeSubmission(
    late_policy_status="none",
    missing=False,
  )
  submission.grade = "0"
  submission.posted_grade = "0"
  submission.entered_grade = "0"
  submission.score = 0
  assignment = FakeAssignment(
    assignment_id=71,
    due_at="2026-03-01T00:00:00+00:00",
    submissions_by_user={1071: submission},
  )
  course = FakeCourse([assignment], [FakeStudent(1071)])

  stats = cleanup_missing_by_due_date(
    course,
    now=datetime(2026, 2, 16, tzinfo=timezone.utc),
  )

  assert submission.edit_calls == []
  assert stats["placeholder_grade_needs_clear"] == 1
  assert stats["placeholder_grade_clear_attempted"] == 0
  assert stats["placeholder_grade_clear_succeeded"] == 0


def test_cleanup_missing_skips_excused_submissions():
  submission = FakeSubmission(
    excused=True,
    late_policy_status="missing",
  )
  assignment = FakeAssignment(
    assignment_id=8,
    due_at="2026-02-01T00:00:00+00:00",
    submissions_by_user={108: submission},
  )
  course = FakeCourse([assignment], [FakeStudent(108)])

  stats = cleanup_missing_by_due_date(
    course,
    clear_placeholder_grade=True,
    now=datetime(2026, 2, 16, tzinfo=timezone.utc),
  )

  assert submission.edit_calls == []
  assert stats["skipped_excused"] == 1


def test_cleanup_missing_limit_processes_only_first_n_students():
  submissions = {
    201: FakeSubmission(late_policy_status="none"),
    202: FakeSubmission(late_policy_status="none"),
    203: FakeSubmission(late_policy_status="none"),
  }
  assignment = FakeAssignment(
    assignment_id=9,
    due_at="2026-02-01T00:00:00+00:00",
    submissions_by_user=submissions,
  )
  course = FakeCourse([assignment], [FakeStudent(201), FakeStudent(202), FakeStudent(203)])

  stats = cleanup_missing_by_due_date(
    course,
    limit=2,
    now=datetime(2026, 2, 16, tzinfo=timezone.utc),
  )

  assert submissions[201].edit_calls == [{"late_policy_status": "missing"}]
  assert submissions[202].edit_calls == [{"late_policy_status": "missing"}]
  assert submissions[203].edit_calls == []
  assert stats["students_available"] == 3
  assert stats["student_limit"] == 2
  assert stats["students_considered"] == 2


def test_cleanup_missing_reporter_renders_final_table():
  stream = StringIO()
  reporter = CleanupMissingReporter(stream=stream, live=False)
  reporter.start(total_assignments=1, total_students=1, student_limit=0)
  reporter.add_assignment_summary(
    AssignmentCleanupSummary(
      index=1,
      total=1,
      assignment_id=42,
      assignment_name="Project 1",
      unsubmitted=3,
      updated_to_missing=2,
      updated_to_none=1,
      unchanged=0,
      skipped_excused=0,
      skipped_submitted=0,
      skipped_existing_grade=0,
      skipped_no_due_date=0,
      errors=0,
    )
  )
  reporter.finish(
    {
      "assignments_considered": 1,
      "students_considered": 1,
      "unsubmitted_considered": 3,
      "updated_to_missing": 2,
      "updated_to_none": 1,
      "skipped_existing_grade": 0,
      "errors": 0,
    }
  )

  output = stream.getvalue()
  assert "cleanup-missing" in output
  assert "Columns:" in output
  assert "ETA" in output
  assert "Project 1" in output
  assert "TOTAL" in output


def test_get_quiz_results_downloads_student_analysis_and_numbers_likert_values(
    tmp_path, monkeypatch
):
  class FakeReport:
    id = 78

    def __init__(self, file=None, progress=None):
      self.file = file
      self.progress = progress

  class FakeQuiz:
    def __init__(self):
      self.id = 12
      self.title = "Peer Review"
      self.quiz_type = "graded_survey"

    def create_report(self, report_type):
      assert report_type == "student_analysis"
      return FakeReport()

    def get_quiz_report(self, report_id):
      assert report_id == 78
      return FakeReport(file={"url": "https://canvas.example.test/report.csv"})

    def get_questions(self):
      question = type("Question", (), {})()
      question.question_type = "multiple_choice_question"
      question.answers = [
        {"answer_text": "Strongly Disagree / Terrible"},
        {"answer_text": "Disagree / Weak"},
        {"answer_text": "Agree / Good"},
        {"answer_text": "Strongly Agree / Excellent"},
      ]
      return [question]

  class FakeResponse:
    content = (
      b"Student,Question 1,Feedback\n"
      b"Reviewer,Agree / Good,Helpful explanation\n"
    )

    def raise_for_status(self):
      return None

  monkeypatch.setattr(
    "lms_interface.quiz_reports.requests.get", lambda *args, **kwargs: FakeResponse()
  )

  quiz = FakeQuiz()
  course = type(
    "Course",
    (),
    {
      "course": type("ApiCourse", (), {"get_quiz": lambda self, quiz_id: quiz})(),
      "canvas_interface": type("CanvasInterface", (), {"canvas_key": "key"})(),
    },
  )()
  output_path = tmp_path / "quiz-results.csv"

  count = get_quiz_results(course, 12, output_path)

  assert count == 1
  assert output_path.read_text() == (
    "Student,Question 1,Feedback\nReviewer,3,Helpful explanation\n"
  )

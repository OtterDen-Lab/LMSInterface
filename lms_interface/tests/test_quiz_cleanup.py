from __future__ import annotations

import csv
from types import SimpleNamespace

import pytest

from lms_interface.quiz_cleanup import (
  FILL_IN_BLANKS,
  Tolerance,
  analyze_item,
  classify_answer,
  collect_quiz_cleanup,
  floor_partial_credit,
  format_report,
  parse_number,
  question_spec_from_canvas,
  select_attempt,
  write_findings_csv,
)


def rule_for(student, accepted, **tol):
  match = classify_answer(student, accepted, Tolerance(**tol))
  return None if match is None else match.rule


# ---- rules ---------------------------------------------------------------


@pytest.mark.parametrize("student", ["1.0002", " 1.0002 ", "1.00", "+1.0001", "1.0001e0"])
def test_float_within_tolerance(student):
  assert rule_for(student, ["1.0001"]) == "F"


def test_float_outside_tolerance():
  assert rule_for("1.1", ["1.0001"]) is None
  assert rule_for("1.0002", ["1.0001"], rel_tol=1e-6) is None


def test_tolerance_is_relative_to_accepted_answer():
  # Window is 0.1% of the accepted 10.0, i.e. +/- 0.01.
  assert rule_for("10.01", ["10.0"]) == "F"
  assert rule_for("9.99", ["10.0"]) == "F"
  assert rule_for("10.0101", ["10.0"]) is None
  # A huge student answer must not widen its own window.
  assert rule_for("1000.0", ["999.0"]) is None  # 1.0 > 0.999
  assert rule_for("999.99", ["999.0"]) == "F"
  # Accepted 0.0 still has a (tiny) absolute window.
  assert rule_for("0.0000000001", ["0.0"]) == "F"
  assert rule_for("0.001", ["0.0"]) is None


def test_integer_answers_must_match_exactly():
  assert rule_for("128.0", ["128"]) == "F"
  assert rule_for("128.1", ["128"]) is None
  assert rule_for("127", ["128"]) is None


def test_prefixed_numbers_only_match_same_format():
  assert rule_for("0x80", ["128"]) is None
  assert rule_for("128", ["0x80"]) is None
  assert rule_for("0X80", ["0x80"]) == "F"
  assert rule_for("0x080", ["0x80"]) == "F"


@pytest.mark.parametrize("student", ["1, 2", "1 ,2", "(1,2)", "[1, 2]", "1 2", "1;2", "( 1 , 2.0 )"])
def test_list_variants(student):
  assert rule_for(student, ["1,2"]) == "L"


def test_list_order_and_length():
  assert rule_for("2,1", ["1,2"]) is None
  assert rule_for("2,1", ["1,2"], unordered_lists=True) == "L"
  assert rule_for("1,2,3", ["1,2"]) is None
  assert rule_for("1,2", ["1,1"], unordered_lists=True) is None


def test_list_with_words():
  assert rule_for("(A, b)", ["a,b"]) == "L"


def test_units_flagged_for_review():
  match = classify_answer("128 bytes", ["128"])
  assert match.rule == "U" and not match.auto
  assert rule_for("128B", ["128"]) == "U"  # could be bits or bytes: review only
  assert rule_for("about 1.0002 ms", ["1.0001"]) == "U"
  assert rule_for("50%", ["50"]) == "U"


def test_units_requires_exactly_one_number():
  assert rule_for("128 bytes or 256 bytes", ["128"]) is None
  assert rule_for("2^7 = 128", ["128"]) is None
  assert rule_for("x86 128", ["128"]) == "U"


def test_units_does_not_split_hex():
  assert rule_for("0x80 bytes", ["128"]) is None


def test_leading_zero_width_is_review_only():
  match = classify_answer("00001011", ["0001011"])
  assert match.rule == "Z" and not match.auto
  assert rule_for("007", ["7"]) == "Z"
  assert rule_for("0.5", [".5"]) == "F"
  assert rule_for("01011", ["0001011", "1011.0"]) == "Z"
  assert rule_for("1011", ["0001011", "1011.0"]) == "F"  # an accepted answer has the same width
  assert rule_for("(01, 10)", ["1,10"]) is None  # list tokens keep their width too


def test_float_reason_shows_difference():
  match = classify_answer("308.7075", ["308.6684"])
  assert match.rule == "F" and "off by 0.039" in match.reason


def test_empty_and_plain_wrong_answers():
  assert rule_for("", ["128"]) is None
  assert rule_for("   ", ["128"]) is None
  assert rule_for("banana", ["128"]) is None
  assert parse_number("1,000") is None


def test_floor_partial_credit():
  assert floor_partial_credit(4, 3, 4) == 3
  assert floor_partial_credit(4, 2, 3) == 2
  assert floor_partial_credit(1, 2, 3) == 0
  assert floor_partial_credit(1.5, 3, 3) == 1.5


# ---- per-question analysis --------------------------------------------------


def fimb_question(qid=10, points=4):
  return SimpleNamespace(
    id=qid, question_type=FILL_IN_BLANKS, question_name="addr", points_possible=points,
    answers=[
      {"id": 1, "text": "1.25", "blank_id": "a", "weight": 100},
      {"id": 2, "text": "1,2", "blank_id": "b", "weight": 100},
      {"id": 3, "text": "128", "blank_id": "c", "weight": 100},
      {"id": 4, "text": "7", "blank_id": "d", "weight": 100},
    ],
  )


def test_fill_in_blanks_floor_formula_and_review():
  spec = question_spec_from_canvas(fimb_question(), slot="Q1")
  item = {"question_id": 10, "points": 1.0, "correct": "partial",
          "answer_for_a": "1.250001", "answer_id_for_a": None,
          "answer_for_b": "(1, 2)", "answer_id_for_b": None,
          "answer_for_c": "128 bytes", "answer_id_for_c": None,
          "answer_for_d": "7", "answer_id_for_d": 4}
  finding = analyze_item(spec, item, student="S", user_id=1)
  assert [b.match.rule if b.match else None for b in finding.blanks] == ["F", "L", "U", None]
  assert finding.points_proposed == 3  # floor(4 * 3/4)
  assert finding.points_if_reviewed == 4
  assert finding.cell == "FLU?"


def test_existing_manual_override_is_respected():
  spec = question_spec_from_canvas(fimb_question(), slot="Q1")
  item = {"question_id": 10, "points": 4.0, "correct": "partial",
          "answer_for_a": "1.250001", "answer_for_b": "1,2",
          "answer_for_c": "128", "answer_for_d": "7"}
  finding = analyze_item(spec, item, student="S", user_id=1)
  assert finding.points_proposed == 4
  assert not finding.gains
  assert finding.cell == "f"


def test_lowercase_cells_are_explained_in_details():
  from lms_interface.quiz_cleanup import CleanupReport

  spec = question_spec_from_canvas(fimb_question(), slot="Q1")
  base = {"question_id": 10, "answer_for_b": "1,2", "answer_for_c": "128", "answer_for_d": "7"}
  handled = analyze_item(spec, dict(base, points=4.0, answer_for_a="1.250001"),
                         student="Student 1", user_id=1)
  spec2 = question_spec_from_canvas(fimb_question(qid=11), slot="Q2")
  gaining = analyze_item(spec2, dict(base, question_id=11, points=3.0, answer_for_a="1.250001"),
                         student="Student 1", user_id=1)
  report = CleanupReport("Quiz", ["Q1", "Q2"], [("Student 1", 1)], [handled, gaining])
  text = format_report(report)
  assert "Q1 [addr]: 4 / 4, no change (fix would give 4)" in text
  assert "lowercase" in text


def test_short_answer_correct_is_skipped():
  question = SimpleNamespace(id=5, question_type="short_answer_question", question_name="q",
                             points_possible=1, answers=[{"id": 9, "text": "1.5", "weight": 100}])
  spec = question_spec_from_canvas(question, slot="Q2")
  assert analyze_item(spec, {"text": "1.5", "correct": True, "points": 1}, student="S", user_id=1) is None
  finding = analyze_item(spec, {"text": "1.50", "correct": False, "points": 0}, student="S", user_id=1)
  assert finding.rules == ("F",) and finding.points_proposed == 1


def test_essay_empty_ungraded_vs_graded():
  question = SimpleNamespace(id=6, question_type="essay_question", question_name="e",
                             points_possible=2, answers=[])
  spec = question_spec_from_canvas(question, slot="Q3")
  finding = analyze_item(spec, {"text": "<p> </p>", "correct": "undefined", "points": 0},
                         student="S", user_id=1)
  assert finding.rules == ("E",) and finding.gains and finding.cell == "E"
  assert analyze_item(spec, {"text": "", "correct": False, "points": 0}, student="S", user_id=1) is None
  assert analyze_item(spec, {"text": "an answer", "correct": "undefined", "points": 0},
                      student="S", user_id=1) is None


def test_select_attempt_keep_highest_and_latest():
  history = [
    {"attempt": 1, "score": 8, "submission_data": [{}]},
    {"attempt": 2, "score": 5, "submission_data": [{}]},
    {"attempt": 3, "score": None, "submission_data": None},
  ]
  assert select_attempt(history, "keep_highest")["attempt"] == 1
  assert select_attempt(history, "keep_latest")["attempt"] == 2
  assert select_attempt([], "keep_highest") is None


# ---- end-to-end with a fake Canvas -------------------------------------------


class FakeQuiz:
  title = "Week 3"
  assignment_id = 99
  scoring_policy = "keep_highest"

  def get_questions(self):
    return [
      fimb_question(qid=10),
      fimb_question(qid=11),  # same group: shares slot Q1
      SimpleNamespace(id=20, question_type="essay_question", question_name="e",
                      points_possible=2, answers=[]),
    ]

  def get_quiz_group(self, group_id):
    return SimpleNamespace(question_points=4)


def test_collect_and_report(tmp_path):
  quiz = FakeQuiz()
  questions = quiz.get_questions()
  questions[0].quiz_group_id = questions[1].quiz_group_id = 7
  quiz.get_questions = lambda **kw: questions

  submissions = [
    SimpleNamespace(user_id=1, user={"name": "Ada"}, submission_history=[{
      "attempt": 1, "score": 3, "submission_data": [
        {"question_id": 11, "points": 1, "answer_for_a": "1.25", "answer_id_for_a": 1,
         "answer_for_b": "[1,2]", "answer_for_c": "128", "answer_for_d": "8"},
        {"question_id": 20, "points": 0, "correct": "undefined", "text": ""},
      ]}]),
    SimpleNamespace(user_id=2, user={"name": "Bo"}, submission_history=[{
      "attempt": 1, "score": 6, "submission_data": [
        {"question_id": 10, "points": 4, "answer_for_a": "1.25", "answer_for_b": "1,2",
         "answer_for_c": "128", "answer_for_d": "7"},
        {"question_id": 20, "points": 2, "correct": True, "text": "words"},
      ]}]),
    SimpleNamespace(user_id=3, user={"name": "Cy"}, submission_history=[]),
  ]
  assignment = SimpleNamespace(get_submissions=lambda **kw: submissions, quiz_id=5)
  course = SimpleNamespace(get_quiz=lambda qid: quiz, get_assignment=lambda aid: assignment)
  interface = SimpleNamespace(resolve_student_name=lambda uid, raw_name=None: f"Student {uid}")
  canvas_course = SimpleNamespace(course=course, canvas_interface=interface)

  report = collect_quiz_cleanup(canvas_course, assignment_id=99)
  assert report.slots == ["Q1", "Q2"]
  assert [s[1] for s in report.students] == [1, 2]
  text = format_report(report)
  assert "Student 1" in text and "Student 2" not in text
  assert "1 -> 3 / 4" in text
  assert "E" in text

  out = tmp_path / "findings.csv"
  assert write_findings_csv(report, out) == 2
  rows = list(csv.DictReader(out.open()))
  assert {r["rule"] for r in rows} == {"L", "E"}


def test_question_bank_draws_are_fetched_per_submission():
  """Bank questions only appear when asking for a specific quiz submission."""
  direct = [SimpleNamespace(id=20, question_type="essay_question", question_name="e",
                            points_possible=2, answers=[])]

  def bank_draw(qid):
    q = fimb_question(qid=qid)
    q.quiz_group_id = 7
    return q

  per_submission = {501: [bank_draw(900)] + direct, 502: [bank_draw(901)] + direct}
  calls = []

  class BankQuiz(FakeQuiz):
    def get_questions(self, **kw):
      calls.append(kw)
      if "quiz_submission_id" in kw:
        return per_submission[kw["quiz_submission_id"]]
      return direct

    def get_submissions(self):
      return [SimpleNamespace(id=501, user_id=1), SimpleNamespace(id=502, user_id=2)]

  def history(qid, b):
    return [{"attempt": 1, "score": 1, "submission_data": [
      {"question_id": qid, "points": 1, "answer_for_a": "1.25", "answer_id_for_a": 1,
       "answer_for_b": b, "answer_for_c": "128", "answer_for_d": "8"},
      {"question_id": 20, "points": 2, "correct": True, "text": "words"},
    ]}]

  submissions = [
    SimpleNamespace(user_id=1, user=None, submission_history=history(900, "1, 2")),
    SimpleNamespace(user_id=2, user=None, submission_history=history(901, "(1,2)")),
  ]
  assignment = SimpleNamespace(get_submissions=lambda **kw: submissions)
  course = SimpleNamespace(get_quiz=lambda qid: BankQuiz(), get_assignment=lambda aid: assignment)
  interface = SimpleNamespace(resolve_student_name=lambda uid, raw_name=None: f"Student {uid}")

  report = collect_quiz_cleanup(SimpleNamespace(course=course, canvas_interface=interface), quiz_id=5)
  assert not report.unknown_question_ids
  assert report.slots == ["Q1", "Q2"]  # both bank draws share the group column
  assert {(f.user_id, f.question.slot, f.rules) for f in report.findings} == {
    (1, "Q1", ("L",)), (2, "Q1", ("L",)),
  }
  assert calls[1:] == [
    {"quiz_submission_id": 501, "quiz_submission_attempt": 1},
    {"quiz_submission_id": 502, "quiz_submission_attempt": 1},
  ]


# ---- applying fixes -----------------------------------------------------------


def _apply_fixture(live_points_q10=1.0):
  """Student 1: auto-fixable FIMB (1 -> 3), a U-only question, an empty essay."""
  from lms_interface.quiz_cleanup import CleanupReport

  fimb = question_spec_from_canvas(fimb_question(qid=10), slot="Q1")
  units_only = question_spec_from_canvas(fimb_question(qid=11), slot="Q2")
  essay = question_spec_from_canvas(
    SimpleNamespace(id=20, question_type="essay_question", question_name="e",
                    points_possible=2, answers=[]), slot="Q3")
  findings = [
    analyze_item(fimb, {"question_id": 10, "points": 1.0, "answer_for_a": "1.250001",
                        "answer_for_b": "(1, 2)", "answer_for_c": "nope", "answer_for_d": "7"},
                 student="Student 1", user_id=1, attempt=2),
    analyze_item(units_only, {"question_id": 11, "points": 3.0, "answer_for_a": "1.25",
                              "answer_for_b": "1,2", "answer_for_c": "128 bytes",
                              "answer_for_d": "7"},
                 student="Student 1", user_id=1, attempt=2),
    analyze_item(essay, {"question_id": 20, "points": 0, "correct": "undefined", "text": ""},
                 student="Student 1", user_id=1, attempt=2),
  ]
  live = [{"attempt": 2, "submission_data": [
    {"question_id": 10, "points": live_points_q10},
    {"question_id": 11, "points": 3.0},
    {"question_id": 20, "points": 0},
  ]}]
  calls = []

  class FakeQuizSubmission:
    id = 501

    def update_score_and_comments(self, **kwargs):
      calls.append(kwargs)
      return SimpleNamespace(score=42)

  catalog = SimpleNamespace(quiz_submission=lambda uid: FakeQuizSubmission() if uid == 1 else None)
  assignment = SimpleNamespace(
    get_submission=lambda uid, **kw: SimpleNamespace(submission_history=live))
  report = CleanupReport("Quiz", ["Q1", "Q2", "Q3"], [("Student 1", 1)], findings,
                         assignment=assignment, catalog=catalog)
  return report, calls


def test_plan_fixes_auto_rules_only():
  from lms_interface.quiz_cleanup import format_plan, plan_fixes

  report, _ = _apply_fixture()
  fixes = plan_fixes(report)
  assert len(fixes) == 1
  planned = {q.question_id: q.new_score for q in fixes[0].questions}
  assert planned == {10: 3.0, 20: 0.0}  # Q2 is U-only: never written
  text = format_plan(report, fixes)
  assert "Student 1 (attempt 2): Q1 1->3 (FL), Q3 0->0 (E)" in text


def test_apply_fixes_sends_one_update_per_student():
  from lms_interface.quiz_cleanup import apply_fixes, plan_fixes

  report, calls = _apply_fixture()
  result = apply_fixes(report, plan_fixes(report))
  assert calls == [{"quiz_submissions": [
    {"attempt": 2, "questions": {"10": {"score": 3.0}, "20": {"score": 0.0}}}
  ]}]
  assert (result.students_updated, result.questions_updated) == (1, 2)
  assert not result.skipped and not result.failed


def test_apply_fixes_skips_scores_changed_since_report():
  from lms_interface.quiz_cleanup import apply_fixes, plan_fixes

  report, calls = _apply_fixture(live_points_q10=4.0)  # manual override in the meantime
  result = apply_fixes(report, plan_fixes(report))
  assert calls[0]["quiz_submissions"][0]["questions"] == {"20": {"score": 0.0}}
  assert len(result.skipped) == 1 and "score changed in Canvas" in result.skipped[0]


def test_apply_fixes_records_failures():
  from lms_interface.quiz_cleanup import apply_fixes, plan_fixes

  report, _ = _apply_fixture()

  class Broken:
    id = 501

    def update_score_and_comments(self, **kwargs):
      raise RuntimeError("boom")

  report.catalog = SimpleNamespace(quiz_submission=lambda uid: Broken())
  result = apply_fixes(report, plan_fixes(report))
  assert result.students_updated == 0
  assert result.failed == ["Student 1: boom"]

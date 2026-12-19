from __future__ import annotations

import io
from types import SimpleNamespace

from rich.console import Console

from lms_interface.quiz_cleanup import LoadedQuiz, question_spec_from_canvas
from lms_interface.quiz_grader import (
  CanvasGradeWriter,
  GradingSession,
  build_queue,
  html_to_text,
  parse_entry,
)


class NoShuffle:
  """Keeps Canvas order so tests can assert on sequence."""

  def shuffle(self, items):
    pass


def essay(qid, slot, points=2, text="<p>Explain recursion.</p>"):
  return question_spec_from_canvas(
    SimpleNamespace(id=qid, question_type="essay_question", question_name=f"Essay {qid}",
                    points_possible=points, question_text=text, answers=[]),
    slot=slot)


def ungraded(qid, text):
  return {"question_id": qid, "points": 0, "correct": "undefined", "text": text}


def loaded_quiz(attempts, specs, slots):
  catalog = SimpleNamespace(specs={s.question_id: s for s in specs}, quiz_submission=None)
  return LoadedQuiz(quiz=None, assignment=None, catalog=catalog, slots=slots, attempts=attempts)


# ---- parsing -----------------------------------------------------------------


def test_parse_entry():
  saved = ["missed base case", "good"]
  assert parse_entry("", 2, saved).action == "skip"
  assert parse_entry(" q ", 2, saved).action == "quit"
  assert parse_entry("b", 2, saved).action == "back"
  e = parse_entry("1.5  needs more detail ", 2, saved)
  assert (e.action, e.score, e.comment) == ("score", 1.5, "needs more detail")
  e = parse_entry("1 #1", 2, saved)
  assert (e.score, e.comment) == (1, "missed base case")
  assert parse_entry("2", 2, saved).comment == ""
  assert parse_entry("3", 2, saved).action == "error"
  assert parse_entry("-1", 2, saved).action == "error"
  assert parse_entry("1 #9", 2, saved).action == "error"
  assert parse_entry("great job", 2, saved).action == "error"
  assert parse_entry("1 see #2 above", 2, saved).comment == "see #2 above"


def test_html_to_text():
  html = ("<p>First&nbsp;line<br>second</p><ul><li>a</li><li>b</li></ul>"
          '<img src="x.png" alt="diagram"><script>bad()</script>')
  assert html_to_text(html) == "First line\nsecond\n\n• a\n• b\n[image: diagram]"


# ---- queue ---------------------------------------------------------------------


def test_build_queue_groups_variants_and_skips_graded():
  a, b, other = essay(1, "Q2"), essay(2, "Q2"), essay(3, "Q1")
  attempts = [
    ("Student 1", 1, {"attempt": 1, "submission_data": [ungraded(1, "x"), ungraded(3, "y")]}),
    ("Student 2", 2, {"attempt": 1, "submission_data": [ungraded(2, "x")]}),
    ("Student 3", 3, {"attempt": 1, "submission_data": [ungraded(1, "x"),
                                                       {"question_id": 3, "points": 2,
                                                        "correct": True, "text": "z"}]}),
  ]
  queue = build_queue(loaded_quiz(attempts, [a, b, other], ["Q1", "Q2"]), rng=NoShuffle())
  assert list(queue) == ["Q1", "Q2"]
  assert [i.user_id for i in queue["Q1"]] == [1]
  assert [(i.user_id, i.spec.question_id) for i in queue["Q2"]] == [(1, 1), (3, 1), (2, 2)]

  regrade = build_queue(loaded_quiz(attempts, [a, b, other], ["Q1", "Q2"]), regrade=True,
                        rng=NoShuffle())
  assert [i.user_id for i in regrade["Q1"]] == [1, 3]
  assert regrade["Q1"][1].expected_graded and regrade["Q1"][1].expected_points == 2


def test_build_queue_shuffles_each_question_independently():
  import random

  q1, q2, v1, v2 = essay(1, "Q1"), essay(2, "Q2"), essay(3, "Q3"), essay(4, "Q3")
  attempts = [
    (f"Student {u}", u, {"attempt": 1, "submission_data": [
      ungraded(1, "a"), ungraded(2, "b"), ungraded(3 if u % 2 else 4, "c")]})
    for u in range(1, 41)
  ]
  loaded = loaded_quiz(attempts, [q1, q2, v1, v2], ["Q1", "Q2", "Q3"])
  queue = build_queue(loaded, rng=random.Random(7))
  order = {slot: [i.user_id for i in items] for slot, items in queue.items()}

  canvas_order = list(range(1, 41))
  assert sorted(order["Q1"]) == canvas_order
  assert order["Q1"] != canvas_order
  assert order["Q1"] != order["Q2"]  # each question gets its own order
  # Variants stay grouped even after shuffling.
  variants = [i.spec.question_id for i in queue["Q3"]]
  assert variants == sorted(variants, key=variants.index)
  assert len({tuple(variants[:20]), tuple(variants[20:])}) == 2

  # A seeded rng reproduces the same order.
  again = build_queue(loaded, rng=random.Random(7))
  assert [i.user_id for i in again["Q1"]] == order["Q1"]


# ---- session -------------------------------------------------------------------


class RecordingWriter:
  def __init__(self, fail_for=()):
    self.saves = []
    self.fail_for = set(fail_for)

  def save(self, item, score, comment):
    if item.user_id in self.fail_for:
      return False, "changed in Canvas"
    self.saves.append((item.user_id, score, comment))
    return True, "saved"


def session_for(inputs, writer, n=3):
  spec = essay(1, "Q1")
  attempts = [(f"Student {u}", u, {"attempt": 1, "submission_data": [ungraded(1, f"answer {u}")]})
              for u in range(1, n + 1)]
  queue = build_queue(loaded_quiz(attempts, [spec], ["Q1"]), rng=NoShuffle())
  out = io.StringIO()
  feed = iter(inputs)
  session = GradingSession(queue, writer, console=Console(file=out, width=100),
                           prompt=lambda _: next(feed))
  return session, queue, out


def test_session_scores_comments_and_saved_comment_reuse():
  writer = RecordingWriter()
  session, queue, out = session_for(["2", "1 missed base case", "1 #1"], writer)
  session.run("Q1")
  assert writer.saves == [(1, 2.0, ""), (2, 1.0, "missed base case"), (3, 1.0, "missed base case")]
  assert session.saved_comments["Q1"] == ["missed base case"]
  text = out.getvalue()
  assert "Explain recursion." in text and "answer 3" in text
  assert "#1 missed base case" in text
  assert "3 graded this session (2×1, 1×2), 0 still ungraded" in text


def test_session_skip_back_error_and_quit():
  writer = RecordingWriter()
  # skip 1, score 2, back to 2 and re-score, bad input, quit on 3
  session, queue, out = session_for(["", "2", "b", "0.5", "7", "q"], writer)
  session.run("Q1")
  assert writer.saves == [(2, 2.0, ""), (2, 0.5, "")]
  assert queue["Q1"][1].scored == 0.5
  assert "Score must be between 0 and 2" in out.getvalue()
  assert "2 still ungraded" in out.getvalue()


def test_session_resumes_at_first_ungraded_and_reports_failed_saves():
  writer = RecordingWriter(fail_for={2})
  session, queue, out = session_for(["1", "1", "1"], writer)
  session.run("Q1")
  assert [s[0] for s in writer.saves] == [1, 3]
  assert "Not saved: changed in Canvas" in out.getvalue()
  assert not queue["Q1"][1].done

  # Running again only revisits the unsaved answer, then stops.
  writer.fail_for.clear()
  session.prompt = lambda _: "2"
  session.run("Q1")
  assert [s[0] for s in writer.saves] == [1, 3, 2]


def test_going_back_then_forward_skips_graded_answers():
  writer = RecordingWriter()
  # score 1, score 2, back to 2, back to 1, skip -> jumps past graded 2 to 3
  session, queue, out = session_for(["1", "1", "b", "b", "", "2"], writer)
  session.run("Q1")
  assert writer.saves == [(1, 1.0, ""), (2, 1.0, ""), (3, 2.0, "")]
  assert all(i.done for i in queue["Q1"])


def test_skipped_answers_stay_for_later():
  writer = RecordingWriter()
  session, queue, out = session_for(["1", "", "1"], writer)
  session.run("Q1")
  assert [s[0] for s in writer.saves] == [1, 3]
  assert "1 still ungraded" in out.getvalue()


def test_question_picker():
  writer = RecordingWriter()
  session, queue, out = session_for(["1", "2", "q", "q"], writer, n=2)
  session.run()
  assert "Q1 Essay 1 (essay, 2 pts): 2 to grade" in out.getvalue()
  assert writer.saves == [(1, 2.0, "")]


# ---- Canvas writer ---------------------------------------------------------------


def test_canvas_writer_payload_and_stale_check():
  calls = []
  spec = essay(10, "Q1")
  live = {"attempt": 2, "submission_data": [ungraded(10, "hi")]}

  class FakeQuizSubmission:
    def update_score_and_comments(self, **kwargs):
      calls.append(kwargs)

  catalog = SimpleNamespace(specs={10: spec}, quiz_submission=lambda uid: FakeQuizSubmission())
  assignment = SimpleNamespace(
    get_submission=lambda uid, **kw: SimpleNamespace(submission_history=[live]))
  loaded = LoadedQuiz(None, assignment, catalog, ["Q1"],
                      [("Student 1", 1, {"attempt": 2, "submission_data": [ungraded(10, "hi")]})])
  item = build_queue(loaded)["Q1"][0]
  writer = CanvasGradeWriter(loaded)

  assert writer.save(item, 1.5, "ok") == (True, "saved")
  assert calls == [{"quiz_submissions": [
    {"attempt": 2, "questions": {"10": {"score": 1.5, "comment": "ok"}}}]}]

  # Someone graded it in SpeedGrader since loading: refuse.
  live["submission_data"] = [{"question_id": 10, "points": 2, "correct": True, "text": "hi"}]
  ok, message = writer.save(item, 1.0, "")
  assert not ok and "changed in Canvas" in message
  assert len(calls) == 1


def test_brackets_in_comments_and_names_are_shown_literally():
  writer = RecordingWriter()
  session, queue, out = session_for(["1 see [/] and arr[i]", "b", "q"], writer)
  queue["Q1"][0].spec.name = "Bits [7:0]"
  session.run("Q1")
  text = out.getvalue()
  assert "see [/] and arr[i]" in text and "Bits [7:0]" in text


def test_ctrl_c_and_ctrl_d_exit_cleanly():
  for error in (KeyboardInterrupt, EOFError):
    writer = RecordingWriter()
    inputs = iter(["2"])

    def prompt(_):
      try:
        return next(inputs)
      except StopIteration:
        raise error

    session, queue, out = session_for([], writer)
    session.prompt = prompt
    session.run("Q1")
    assert writer.saves == [(1, 2.0, "")]
    assert "already saved in Canvas" in out.getvalue()

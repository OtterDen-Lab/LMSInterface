"""Find Classic Quiz answers that Canvas marked wrong only because of formatting.

Canvas grades short-answer and fill-in-multiple-blanks questions by exact
(case-insensitive) string comparison. This module re-checks the blanks Canvas
marked wrong against a small set of rules:

* ``F`` (float): the answer parses as a number within tolerance of an accepted one.
* ``L`` (list): after stripping brackets and splitting on commas, semicolons or
  whitespace, the elements match an accepted list.
* ``U`` (units): the answer contains exactly one number, which matches, plus
  extra text such as a unit. Always flagged for review rather than fixed,
  because the extra text may itself be the mistake ("128 bits" vs "128 bytes").
* ``Z`` (leading zeros): the same integer with a different number of leading
  zeros ("00001011" vs "0001011"). Flagged for review, since the width is
  often what a binary/hex question is testing.
* ``E`` (empty): an essay or file-upload question left blank that still needs
  manual grading.

The rules are plain functions over strings so they can be tested without
Canvas. ``collect_quiz_cleanup`` adds the Canvas data access and
``plan_fixes``/``apply_fixes`` write the automatic (F, L, E) changes back as
per-question scores. Review-only rules (U, Z) are never written.
"""

from __future__ import annotations

import csv
import dataclasses
import html
import logging
import math
import re
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence

log = logging.getLogger(__name__)

AUTO_RULES = frozenset({"E", "F", "L"})
REVIEW_RULES = frozenset({"U", "Z"})

SHORT_ANSWER = "short_answer_question"
FILL_IN_BLANKS = "fill_in_multiple_blanks_question"
ESSAY = "essay_question"
FILE_UPLOAD = "file_upload_question"
TEXT_QUESTION_TYPES = frozenset({SHORT_ANSWER, FILL_IN_BLANKS})
MANUAL_QUESTION_TYPES = frozenset({ESSAY, FILE_UPLOAD})


# --------------------------------------------------------------------------
# Rules (pure string logic)
# --------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Tolerance:
    """How closely a non-integer number must match an accepted one.

    A student answer matches when it is within ``rel_tol`` x |accepted| of the
    accepted answer (or ``abs_tol``, whichever is larger, so an accepted 0.0
    still has a window). Integer answers (and hex/binary/octal) must match
    exactly regardless.
    """

    rel_tol: float = 1e-3
    abs_tol: float = 1e-9
    unordered_lists: bool = False


@dataclasses.dataclass(frozen=True)
class Number:
    value: float
    kind: str  # "int", "float", "0x", "0b", "0o"


@dataclasses.dataclass(frozen=True)
class Match:
    rule: str
    reason: str

    @property
    def auto(self) -> bool:
        return self.rule in AUTO_RULES


_NUMBER_PATTERN = (
    r"[-+]?(?:0[xX][0-9a-fA-F]+|0[bB][01]+|0[oO][0-7]+"
    r"|(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)"
)
_NUMBER_FULL_RE = re.compile(_NUMBER_PATTERN)
# Inside free text: don't start a number in the middle of a word or decimal.
_NUMBER_SEARCH_RE = re.compile(r"(?<![\w.])" + _NUMBER_PATTERN)
_LIST_SPLIT_RE = re.compile(r"[\s,;]+")
_BRACKETS = {"(": ")", "[": "]", "{": "}"}


def normalize_text(text: Any) -> str:
    """Canvas's own comparison: surrounding whitespace and case are ignored."""
    return html.unescape(str(text or "")).strip().casefold()


def parse_number(text: str) -> Optional[Number]:
    """Parse a whole string as one number, or return None."""
    s = html.unescape(str(text or "")).strip()
    if not _NUMBER_FULL_RE.fullmatch(s):
        return None
    prefix = s.lstrip("+-")[:2].lower()
    if prefix in {"0x", "0b", "0o"}:
        return Number(float(int(s, 0)), prefix)
    kind = "int" if re.fullmatch(r"[-+]?\d+", s) else "float"
    return Number(float(s), kind)


def numbers_match(student: Number, accepted: Number, tol: Tolerance) -> bool:
    prefixed = {"0x", "0b", "0o"}
    if student.kind in prefixed or accepted.kind in prefixed:
        # "0x80" should not stand in for "128" (or vice versa): the format is
        # usually the point of the question.
        return student.kind == accepted.kind and student.value == accepted.value
    if accepted.kind == "int":
        return student.value == accepted.value
    # Tolerance is relative to the accepted answer only. math.isclose scales by
    # the larger of the two values, which would let a student's own answer
    # widen the window it is judged by.
    allowed = max(tol.rel_tol * abs(accepted.value), tol.abs_tol)
    return abs(student.value - accepted.value) <= allowed


_LEADING_ZERO_RE = re.compile(r"[-+]?0+(?=\d)")


def leading_zeros(text: str) -> int:
    """Count leading zeros before the first significant integer digit."""
    found = _LEADING_ZERO_RE.match(html.unescape(str(text or "")).strip())
    return 0 if found is None else len(found.group(0).lstrip("+-"))


def _difference(student: Number, accepted: Number) -> str:
    diff = abs(student.value - accepted.value)
    if diff == 0:
        return ""
    if accepted.value:
        return f" (off by {diff:.2g}, {diff / abs(accepted.value):.2%})"
    return f" (off by {diff:.2g})"


def _tokens_match(student: str, accepted: str, tol: Tolerance) -> bool:
    s_num, a_num = parse_number(student), parse_number(accepted)
    if s_num is not None and a_num is not None:
        if leading_zeros(student) != leading_zeros(accepted):
            return False
        return numbers_match(s_num, a_num, tol)
    return normalize_text(student) == normalize_text(accepted)


def split_list(text: str) -> list[str]:
    s = html.unescape(str(text or "")).strip()
    while len(s) >= 2 and s[0] in _BRACKETS and s[-1] == _BRACKETS[s[0]]:
        s = s[1:-1].strip()
    return [t for t in _LIST_SPLIT_RE.split(s) if t]


def check_list(student: str, accepted: Sequence[str], tol: Tolerance) -> Optional[Match]:
    student_tokens = split_list(student)
    for answer in accepted:
        answer_tokens = split_list(answer)
        if len(answer_tokens) < 2 or len(answer_tokens) != len(student_tokens):
            continue
        if tol.unordered_lists:
            remaining = list(answer_tokens)
            ok = True
            for token in student_tokens:
                hit = next(
                    (i for i, a in enumerate(remaining) if _tokens_match(token, a, tol)),
                    None,
                )
                if hit is None:
                    ok = False
                    break
                remaining.pop(hit)
        else:
            ok = all(
                _tokens_match(s, a, tol) for s, a in zip(student_tokens, answer_tokens)
            )
        if ok:
            return Match("L", f"list matches {answer!r}")
    return None


def check_float(student: str, accepted: Sequence[str], tol: Tolerance) -> Optional[Match]:
    student_num = parse_number(student)
    if student_num is None:
        return None
    width_mismatch = None
    for answer in accepted:
        answer_num = parse_number(answer)
        if answer_num is None or not numbers_match(student_num, answer_num, tol):
            continue
        if leading_zeros(student) != leading_zeros(answer):
            width_mismatch = width_mismatch or Match(
                "Z", f"same value as {answer!r} but different leading zeros"
            )
            continue
        return Match("F", f"≈ {answer!r}{_difference(student_num, answer_num)}")
    return width_mismatch


def check_units(student: str, accepted: Sequence[str], tol: Tolerance) -> Optional[Match]:
    text = html.unescape(str(student or ""))
    found = list(_NUMBER_SEARCH_RE.finditer(text))
    if len(found) != 1:
        return None
    number_match = found[0]
    residue = (text[: number_match.start()] + " " + text[number_match.end():]).strip()
    if not re.search(r"[^\W\d_]|%", residue):
        return None
    student_num = parse_number(number_match.group(0))
    if student_num is None:
        return None
    for answer in accepted:
        answer_num = parse_number(answer)
        if answer_num is not None and numbers_match(student_num, answer_num, tol):
            return Match(
                "U",
                f"number ≈ {answer!r}{_difference(student_num, answer_num)} "
                f"with extra text {residue!r}",
            )
    return None


Rule = Callable[[str, Sequence[str], Tolerance], Optional[Match]]

# First match wins. Add new rules here.
TEXT_RULES: list[Rule] = [check_list, check_float, check_units]


def classify_answer(
    student: str, accepted: Sequence[str], tol: Tolerance = Tolerance()
) -> Optional[Match]:
    """Return why a wrong-marked answer might be right, or None."""
    if not str(student or "").strip():
        return None
    for rule in TEXT_RULES:
        result = rule(student, accepted, tol)
        if result is not None:
            return result
    return None


def floor_partial_credit(points_possible: float, correct: int, total: int) -> float:
    """Default partial credit for multi-blank questions: whole points only."""
    if total <= 0:
        return 0.0
    if correct >= total:
        return float(points_possible)
    return float(math.floor(points_possible * correct / total + 1e-9))


# --------------------------------------------------------------------------
# Per-question analysis (Canvas data shapes, no network)
# --------------------------------------------------------------------------


@dataclasses.dataclass
class QuestionSpec:
    question_id: int
    question_type: str
    name: str
    slot: str  # "Q3": position in the quiz; question-group variants share a slot
    points_possible: float
    accepted: dict[str, list[str]]  # blank id ("" for short answer) -> answer texts
    accepted_ids: dict[str, set[int]]
    text: str = ""  # question body (HTML)


@dataclasses.dataclass
class BlankResult:
    blank: str
    student_text: str
    accepted: list[str]
    correct: bool
    match: Optional[Match]


@dataclasses.dataclass
class QuestionFinding:
    student: str
    user_id: int
    attempt: Optional[int]
    question: QuestionSpec
    points_current: Optional[float]
    points_proposed: float  # applying the automatic rules only
    points_if_reviewed: float  # also accepting the review-only rules
    blanks: list[BlankResult] = dataclasses.field(default_factory=list)
    rules: tuple[str, ...] = ()

    @property
    def gains(self) -> bool:
        current = self.points_current or 0.0
        if "E" in self.rules:
            return True  # still waiting on manual grading
        return self.points_if_reviewed > current

    @property
    def cell(self) -> str:
        auto = "".join(r for r in self.rules if r in AUTO_RULES)
        review = "".join(r for r in self.rules if r in REVIEW_RULES)
        code = auto + (review + "?" if review else "")
        return code if self.gains else code.lower()


def _value(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def answer_is_graded(item: dict[str, Any]) -> bool:
    """Canvas marks manually graded questions "undefined" until someone grades them."""
    return item.get("correct") not in (None, "undefined")


def _strip_html(text: Any) -> str:
    return html.unescape(re.sub(r"<[^>]*>", " ", str(text or ""))).strip()


def question_spec_from_canvas(
    question: Any, *, slot: str = "", points_possible: Optional[float] = None
) -> QuestionSpec:
    question_type = _value(question, "question_type", "")
    accepted: dict[str, list[str]] = {}
    accepted_ids: dict[str, set[int]] = {}
    for answer in _value(question, "answers", None) or []:
        weight = _value(answer, "weight", _value(answer, "answer_weight", 100))
        if weight is not None and float(weight) <= 0:
            continue
        text = _value(answer, "text", None)
        if text is None:
            text = _value(answer, "answer_text", "")
        blank = str(_value(answer, "blank_id", "") or "") if question_type == FILL_IN_BLANKS else ""
        accepted.setdefault(blank, []).append(str(text))
        answer_id = _value(answer, "id", None)
        if answer_id is not None:
            accepted_ids.setdefault(blank, set()).add(int(answer_id))
    if points_possible is None:
        points_possible = float(_value(question, "points_possible", 0) or 0)
    return QuestionSpec(
        question_id=int(_value(question, "id")),
        question_type=question_type,
        name=str(_value(question, "question_name", "") or ""),
        slot=slot,
        points_possible=float(points_possible),
        accepted=accepted,
        accepted_ids=accepted_ids,
        text=str(_value(question, "question_text", "") or ""),
    )


def _blank_is_correct(spec: QuestionSpec, blank: str, text: str, answer_id: Any) -> bool:
    if answer_id is not None:
        try:
            if int(answer_id) in spec.accepted_ids.get(blank, set()):
                return True
        except (TypeError, ValueError):
            pass
    target = normalize_text(text)
    return bool(target) and target in {normalize_text(a) for a in spec.accepted.get(blank, [])}


def analyze_item(
    spec: QuestionSpec,
    item: dict[str, Any],
    *,
    student: str,
    user_id: int,
    attempt: Optional[int] = None,
    tol: Tolerance = Tolerance(),
    partial_credit: Callable[[float, int, int], float] = floor_partial_credit,
) -> Optional[QuestionFinding]:
    """Check one question of one submission (a ``submission_data`` entry)."""
    current = item.get("points")
    current = None if current is None else float(current)
    base = dict(student=student, user_id=user_id, attempt=attempt, question=spec,
                points_current=current)

    if spec.question_type in MANUAL_QUESTION_TYPES:
        graded = answer_is_graded(item)
        empty = not _strip_html(item.get("text")) and not item.get("attachment_ids")
        if empty and not graded:
            return QuestionFinding(**base, points_proposed=0.0, points_if_reviewed=0.0,
                                   rules=("E",))
        return None

    if spec.question_type not in TEXT_QUESTION_TYPES:
        return None

    if spec.question_type == SHORT_ANSWER:
        entries = [("", item.get("text"), item.get("answer_id"))]
        if item.get("correct") is True:
            return None
    else:
        entries = [
            (blank, item.get(f"answer_for_{blank}"), item.get(f"answer_id_for_{blank}"))
            for blank in spec.accepted
        ]

    blanks: list[BlankResult] = []
    for blank, text, answer_id in entries:
        text = "" if text is None else str(text)
        accepted = spec.accepted.get(blank, [])
        correct = _blank_is_correct(spec, blank, text, answer_id)
        match = None if correct else classify_answer(text, accepted, tol)
        blanks.append(BlankResult(blank, text, accepted, correct, match))

    matched = [b for b in blanks if b.match is not None]
    if not matched:
        return None

    n_total = len(blanks)
    n_correct = sum(b.correct for b in blanks)
    n_auto = sum(1 for b in matched if b.match.auto)
    n_review = len(matched) - n_auto
    floor_current = current or 0.0
    proposed = max(floor_current, partial_credit(spec.points_possible, n_correct + n_auto, n_total))
    if_reviewed = max(
        floor_current,
        partial_credit(spec.points_possible, n_correct + n_auto + n_review, n_total),
    )
    rules = tuple(sorted({b.match.rule for b in matched}))
    return QuestionFinding(**base, points_proposed=proposed, points_if_reviewed=if_reviewed,
                           blanks=blanks, rules=rules)


def select_attempt(history: Iterable[dict[str, Any]], scoring_policy: Optional[str]) -> Optional[dict[str, Any]]:
    """Pick the attempt whose score Canvas keeps."""
    attempts = [h for h in history if h.get("submission_data")]
    if not attempts:
        return None
    if (scoring_policy or "keep_highest") == "keep_highest":
        return max(attempts, key=lambda h: (h.get("score") if h.get("score") is not None else -math.inf,
                                            h.get("attempt") or 0))
    return max(attempts, key=lambda h: h.get("attempt") or 0)


# --------------------------------------------------------------------------
# Canvas collection and reporting
# --------------------------------------------------------------------------


@dataclasses.dataclass
class CleanupReport:
    quiz_title: str
    slots: list[str]
    students: list[tuple[str, int]]  # every examined submission, in order
    findings: list[QuestionFinding]
    unknown_question_ids: set[int] = dataclasses.field(default_factory=set)
    # Canvas handles needed to write fixes; absent in offline reports.
    quiz: Any = dataclasses.field(default=None, repr=False)
    assignment: Any = dataclasses.field(default=None, repr=False)
    catalog: Optional["QuestionCatalog"] = dataclasses.field(default=None, repr=False)


class QuestionCatalog:
    """Question specs by id, including questions drawn from question banks.

    The quiz-level question list only has questions placed directly in the
    quiz. Bank-drawn questions are fetched per quiz submission (the questions
    that student was shown) the first time an unknown id turns up.
    """

    def __init__(self, quiz: Any):
        self.quiz = quiz
        self.specs: dict[int, QuestionSpec] = {}
        self.slot_keys: dict[int, tuple] = {}
        self._group_points: dict[int, float] = {}
        self._quiz_submissions: Optional[dict[int, Any]] = None
        self._direct_ids: set[int] = set()
        self._add(quiz.get_questions())
        self._direct_ids = set(self.specs)

    def _points_for_group(self, group_id: int, question: Any) -> float:
        if group_id not in self._group_points:
            try:
                self._group_points[group_id] = float(
                    self.quiz.get_quiz_group(group_id).question_points
                )
            except Exception as exc:  # fall back to the question's own points
                log.warning("Could not read quiz group %s: %s", group_id, exc)
                self._group_points[group_id] = float(
                    _value(question, "points_possible", 0) or 0
                )
        return self._group_points[group_id]

    def _add(self, questions: Iterable[Any]) -> None:
        for question in questions:
            question_id = int(_value(question, "id"))
            if question_id in self.specs:
                continue
            group_id = _value(question, "quiz_group_id", None)
            points = self._points_for_group(group_id, question) if group_id else None
            self.specs[question_id] = question_spec_from_canvas(
                question, slot="", points_possible=points
            )
            if group_id:
                self.slot_keys[question_id] = ("group", group_id)
            elif not self._direct_ids or question_id in self._direct_ids:
                self.slot_keys[question_id] = ("question", question_id)
            # else: an ungrouped question that only one submission knows about;
            # its column falls back to its position in the submission.

    def quiz_submission(self, user_id: int) -> Any:
        """The student's Classic Quiz submission object (None if not found)."""
        if self._quiz_submissions is None:
            self._quiz_submissions = {}
            for quiz_submission in self.quiz.get_submissions():
                if getattr(quiz_submission, "user_id", None) is not None:
                    self._quiz_submissions[int(quiz_submission.user_id)] = quiz_submission
        return self._quiz_submissions.get(user_id)

    def ensure(self, user_id: int, attempt: Optional[int], question_ids: Iterable[int]) -> None:
        if all(qid in self.specs for qid in question_ids):
            return
        quiz_submission = self.quiz_submission(user_id)
        quiz_submission_id = None if quiz_submission is None else int(quiz_submission.id)
        if quiz_submission_id is None:
            log.warning("No quiz submission found for user %s; bank questions skipped", user_id)
            return
        kwargs: dict[str, Any] = {"quiz_submission_id": quiz_submission_id}
        if attempt is not None:
            kwargs["quiz_submission_attempt"] = attempt
        try:
            self._add(self.quiz.get_questions(**kwargs))
        except Exception as exc:
            log.warning(
                "Could not fetch questions for quiz submission %s: %s",
                quiz_submission_id, exc,
            )


def _assign_slots(
    catalog: QuestionCatalog, answered: list[list[dict[str, Any]]]
) -> list[str]:
    """Label columns Q1..Qn by where each question/group appears in the exam.

    A column's place is the earliest position it occupies in any submission
    (ties: first seen), so shuffled or partially answered exams still line up.
    """
    placement: dict[tuple, tuple[int, int]] = {}
    for items in answered:
        position = 0
        for item in items:
            question_id = int(item.get("question_id"))
            if question_id not in catalog.specs:
                continue
            key = catalog.slot_keys.setdefault(question_id, ("position", position))
            seen = placement.get(key)
            if seen is None:
                placement[key] = (position, len(placement))
            elif position < seen[0]:
                placement[key] = (position, seen[1])
            position += 1
    labels = {
        key: f"Q{index + 1}"
        for index, key in enumerate(sorted(placement, key=placement.__getitem__))
    }
    for question_id, spec in catalog.specs.items():
        key = catalog.slot_keys.get(question_id)
        if key in labels:
            spec.slot = labels[key]
    return list(labels.values())


@dataclasses.dataclass
class LoadedQuiz:
    """A Classic Quiz with each student's counted attempt and every question they saw."""

    quiz: Any
    assignment: Any
    catalog: QuestionCatalog
    slots: list[str]
    attempts: list[tuple[str, int, dict[str, Any]]]  # (label, user_id, history entry)


def load_quiz(
    canvas_course: Any,
    *,
    quiz_id: Optional[int] = None,
    assignment_id: Optional[int] = None,
) -> LoadedQuiz:
    course = canvas_course.course
    if quiz_id is None:
        if assignment_id is None:
            raise ValueError("quiz_id or assignment_id is required")
        quiz_id = getattr(course.get_assignment(assignment_id), "quiz_id", None)
        if quiz_id is None:
            raise ValueError(f"Assignment {assignment_id} is not a Classic Quiz")
    quiz = course.get_quiz(quiz_id)
    assignment = course.get_assignment(quiz.assignment_id)
    catalog = QuestionCatalog(quiz)

    # Pass 1: pick each student's counted attempt and make sure every
    # question they answered (bank draws included) is in the catalog.
    chosen_attempts: list[tuple[str, int, dict[str, Any]]] = []
    for submission in assignment.get_submissions(include=["submission_history", "user"]):
        chosen = select_attempt(
            getattr(submission, "submission_history", None) or [],
            getattr(quiz, "scoring_policy", None),
        )
        if chosen is None:
            continue
        user_id = int(submission.user_id)
        raw_name = _value(getattr(submission, "user", None), "name", None)
        label = canvas_course.canvas_interface.resolve_student_name(user_id, raw_name=raw_name)
        catalog.ensure(
            user_id,
            chosen.get("attempt"),
            [int(item.get("question_id")) for item in chosen["submission_data"]],
        )
        chosen_attempts.append((label, user_id, chosen))

    slots = _assign_slots(catalog, [c[2]["submission_data"] for c in chosen_attempts])
    log.info(
        "Quiz %r: %d distinct questions in %d columns", quiz.title, len(catalog.specs), len(slots)
    )
    return LoadedQuiz(quiz, assignment, catalog, slots, chosen_attempts)


def collect_quiz_cleanup(
    canvas_course: Any,
    *,
    quiz_id: Optional[int] = None,
    assignment_id: Optional[int] = None,
    tol: Tolerance = Tolerance(),
) -> CleanupReport:
    """Read a Classic Quiz's submissions and find answers worth re-scoring."""
    loaded = load_quiz(canvas_course, quiz_id=quiz_id, assignment_id=assignment_id)
    catalog = loaded.catalog
    report = CleanupReport(quiz_title=loaded.quiz.title, slots=loaded.slots, students=[],
                           findings=[], quiz=loaded.quiz, assignment=loaded.assignment,
                           catalog=catalog)
    for label, user_id, chosen in loaded.attempts:
        report.students.append((label, user_id))
        for item in chosen["submission_data"]:
            question_id = int(item.get("question_id"))
            spec = catalog.specs.get(question_id)
            if spec is None:
                report.unknown_question_ids.add(question_id)
                continue
            finding = analyze_item(spec, item, student=label, user_id=user_id,
                                   attempt=chosen.get("attempt"), tol=tol)
            if finding is not None:
                report.findings.append(finding)
    if report.unknown_question_ids:
        log.warning(
            "%d answered question ids could not be resolved and were skipped: %s",
            len(report.unknown_question_ids), sorted(report.unknown_question_ids),
        )
    return report


# --------------------------------------------------------------------------
# Applying fixes
# --------------------------------------------------------------------------


@dataclasses.dataclass
class QuestionFix:
    finding: QuestionFinding
    new_score: float

    @property
    def question_id(self) -> int:
        return self.finding.question.question_id


@dataclasses.dataclass
class StudentFix:
    student: str
    user_id: int
    attempt: Optional[int]
    questions: list[QuestionFix]


@dataclasses.dataclass
class ApplyResult:
    students_updated: int = 0
    questions_updated: int = 0
    skipped: list[str] = dataclasses.field(default_factory=list)
    failed: list[str] = dataclasses.field(default_factory=list)


def plan_fixes(report: CleanupReport) -> list[StudentFix]:
    """Score changes from the automatic rules only (F, L, E).

    Each question's new score is ``points_proposed``, which already applies
    ``max(current, floor(points * correct / total))``. Questions whose only
    matches are review rules (U, Z) are left alone.
    """
    by_student: dict[int, StudentFix] = {}
    for finding in report.findings:
        if "E" in finding.rules:
            new_score = 0.0  # grade it so it leaves the needs-grading queue
        elif finding.points_proposed > (finding.points_current or 0.0):
            new_score = finding.points_proposed
        else:
            continue
        fix = by_student.setdefault(
            finding.user_id,
            StudentFix(finding.student, finding.user_id, finding.attempt, []),
        )
        fix.questions.append(QuestionFix(finding, new_score))
    return list(by_student.values())


def format_plan(report: CleanupReport, fixes: list[StudentFix]) -> str:
    if not fixes:
        return "No automatic fixes to apply."
    slot_order = {slot: i for i, slot in enumerate(report.slots)}
    lines = ["Planned score changes (automatic rules F, L, E only):"]
    for fix in fixes:
        parts = []
        for q in sorted(fix.questions, key=lambda q: slot_order.get(q.finding.question.slot, 0)):
            rules = "".join(r for r in q.finding.rules if r in AUTO_RULES)
            parts.append(
                f"{q.finding.question.slot} {_fmt_points(q.finding.points_current)}"
                f"->{_fmt_points(q.new_score)} ({rules})"
            )
        attempt = f" (attempt {fix.attempt})" if fix.attempt and fix.attempt > 1 else ""
        lines.append(f"  {fix.student}{attempt}: " + ", ".join(parts))
    total = sum(len(f.questions) for f in fixes)
    lines.append(f"{total} question scores for {len(fixes)} students.")
    return "\n".join(lines)


def current_answers(
    assignment: Any, user_id: int, attempt: Optional[int]
) -> Optional[dict[int, dict[str, Any]]]:
    """Re-read a student's answers (with points) for one attempt."""
    submission = assignment.get_submission(user_id, include=["submission_history"])
    for history in getattr(submission, "submission_history", None) or []:
        if history.get("attempt") == attempt and history.get("submission_data"):
            return {int(item["question_id"]): item for item in history["submission_data"]}
    return None


def _current_points(assignment: Any, user_id: int, attempt: Optional[int]) -> Optional[dict[int, Any]]:
    answers = current_answers(assignment, user_id, attempt)
    if answers is None:
        return None
    return {question_id: item.get("points") for question_id, item in answers.items()}


def _same_points(a: Any, b: Optional[float]) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(float(a) - float(b)) < 1e-6


def apply_fixes(report: CleanupReport, fixes: list[StudentFix]) -> ApplyResult:
    """Write planned question scores to Canvas, one request per student.

    Before writing, each student's points are re-read; questions whose score
    changed since the report (e.g. a manual override in the meantime) are
    skipped. Scores are absolute, so re-running after a partial failure is safe.
    """
    if report.assignment is None or report.catalog is None:
        raise ValueError("Report has no Canvas handles; collect it with collect_quiz_cleanup")
    result = ApplyResult()
    for fix in fixes:
        try:
            quiz_submission = report.catalog.quiz_submission(fix.user_id)
            if quiz_submission is None:
                result.failed.append(f"{fix.student}: no quiz submission found")
                continue
            live = _current_points(report.assignment, fix.user_id, fix.attempt)
            if live is None:
                result.skipped.append(f"{fix.student}: attempt {fix.attempt} no longer found")
                continue
            questions = {}
            for q in fix.questions:
                if not _same_points(live.get(q.question_id), q.finding.points_current):
                    result.skipped.append(
                        f"{fix.student} {q.finding.question.slot}: score changed in Canvas "
                        f"({_fmt_points(q.finding.points_current)} -> "
                        f"{_fmt_points(live.get(q.question_id))}) since the report"
                    )
                    continue
                questions[str(q.question_id)] = {"score": q.new_score}
            if not questions:
                continue
            payload: dict[str, Any] = {"questions": questions}
            if fix.attempt is not None:
                payload["attempt"] = fix.attempt
            updated = quiz_submission.update_score_and_comments(quiz_submissions=[payload])
            result.students_updated += 1
            result.questions_updated += len(questions)
            log.info(
                "%s: updated %d question(s); quiz score now %s",
                fix.student, len(questions), getattr(updated, "score", "?"),
            )
        except Exception as exc:
            log.error("%s: update failed: %s", fix.student, exc)
            result.failed.append(f"{fix.student}: {exc}")
    return result


def _short(text: str, width: int = 24) -> str:
    text = text.replace("\n", " ")
    return text if len(text) <= width else text[: width - 1] + "…"


def _fmt_points(value: Optional[float]) -> str:
    if value is None:
        return "-"
    return f"{value:g}"


def format_report(report: CleanupReport, *, show_handled: bool = False) -> str:
    """Render the student x question grid plus a detail list."""
    lines = [f"Quiz cleanup: {report.quiz_title}"]
    by_cell: dict[tuple[int, str], list[QuestionFinding]] = {}
    for finding in report.findings:
        by_cell.setdefault((finding.user_id, finding.question.slot), []).append(finding)

    rows = []
    for label, user_id in report.students:
        cells = []
        for slot in report.slots:
            found = by_cell.get((user_id, slot), [])
            cells.append("".join(f.cell for f in found) or ".")
        if any(c != "." and (show_handled or c != c.lower()) for c in cells):
            rows.append((label, cells))

    gaining = [f for f in report.findings if f.gains]
    shown_students = {label for label, _ in rows}
    if not rows:
        lines.append(f"No issues found across {len(report.students)} submissions.")
    else:
        name_w = max(len("Student"), *(len(r[0]) for r in rows))
        widths = [max(len(slot), *(len(r[1][i]) for r in rows)) for i, slot in enumerate(report.slots)]
        header = "Student".ljust(name_w) + "  " + " ".join(s.rjust(w) for s, w in zip(report.slots, widths))
        lines += ["", header, "-" * len(header)]
        for label, cells in rows:
            lines.append(label.ljust(name_w) + "  " + " ".join(c.rjust(w) for c, w in zip(cells, widths)))
        lines += [
            "",
            "Legend:",
            "  F   number within tolerance of an accepted answer",
            "  L   list that differs only in formatting (spaces, brackets, separators)",
            "  E   empty essay/file upload still waiting to be graded (fix: score 0)",
            "  U?  number matches but has extra text, e.g. units (needs review)",
            "  Z?  same integer, different leading zeros (needs review)",
            "  lowercase (f, l, u?, ...): matched, but the current score is already",
            "      at or above what the fix would give, so nothing would change",
        ]

    detail = [
        f for f in report.findings
        if show_handled or f.gains or f.student in shown_students
    ]
    if detail:
        lines += ["", "Details:"]
        for f in sorted(detail, key=lambda f: (f.student, report.slots.index(f.question.slot))):
            possible = _fmt_points(f.question.points_possible)
            if f.gains:
                score = f"{_fmt_points(f.points_current)} -> {_fmt_points(f.points_proposed)}"
                if f.points_if_reviewed != f.points_proposed:
                    score += f" ({_fmt_points(f.points_if_reviewed)} if reviewed ones accepted)"
                score += f" / {possible}"
            else:
                score = (
                    f"{_fmt_points(f.points_current)} / {possible}, no change "
                    f"(fix would give {_fmt_points(f.points_if_reviewed)})"
                )
            attempt = f" attempt {f.attempt}" if f.attempt and f.attempt > 1 else ""
            lines.append(f"  {f.student} {f.question.slot} [{f.question.name}]{attempt}: {score}")
            if "E" in f.rules:
                lines.append("      empty answer, needs grading -> 0")
            for b in f.blanks:
                if b.match is None:
                    continue
                blank = f"[{b.blank}] " if b.blank else ""
                lines.append(
                    f"      {b.match.rule} {blank}{_short(b.student_text)!r}  "
                    f"{b.match.reason}"
                )

    counts: dict[str, int] = {}
    for f in gaining:
        for rule in f.rules:
            counts[rule] = counts.get(rule, 0) + 1
    summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "none"
    lines += ["", f"{len(report.students)} submissions examined; questions to change by rule: {summary}"]
    return "\n".join(lines)


def write_findings_csv(report: CleanupReport, path: Path) -> int:
    """One row per matched blank (or empty essay) for later review/fixing."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = ["student", "user_id", "attempt", "slot", "question_id", "question_name",
              "question_type", "blank", "rule", "student_answer", "accepted", "reason",
              "points_current", "points_proposed", "points_if_reviewed", "points_possible",
              "changes_score"]
    count = 0
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for f in report.findings:
            common = dict(student=f.student, user_id=f.user_id, attempt=f.attempt,
                          slot=f.question.slot, question_id=f.question.question_id,
                          question_name=f.question.name, question_type=f.question.question_type,
                          points_current=f.points_current, points_proposed=f.points_proposed,
                          points_if_reviewed=f.points_if_reviewed,
                          points_possible=f.question.points_possible, changes_score=f.gains)
            rows = [dict(common, rule="E", reason="empty, ungraded")] if "E" in f.rules else []
            rows += [
                dict(common, blank=b.blank, rule=b.match.rule, student_answer=b.student_text,
                     accepted=" | ".join(b.accepted), reason=b.match.reason)
                for b in f.blanks if b.match is not None
            ]
            for row in rows:
                writer.writerow(row)
                count += 1
    return count

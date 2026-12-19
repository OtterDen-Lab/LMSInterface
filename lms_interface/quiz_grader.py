"""Grade Classic Quiz essay/file-upload answers one question at a time.

Instead of grading each student's whole quiz in SpeedGrader, this walks
through every student's answer to a single question in turn, so answers can
be compared side by side. Each score (and optional comment) is written to
Canvas as soon as it is entered, so quitting part way loses nothing and the
next run resumes with whatever is still ungraded.

Answers are shuffled independently for each question, so the same students
aren't always graded first (or last, when the grader is tired).

Input at the prompt::

    2                 score 2
    1.5 missed edge   score 1.5 with comment "missed edge"
    1 #2              score 1 with saved comment 2
    <enter>           skip this answer
    b                 go back one answer
    q                 stop grading this question
"""

from __future__ import annotations

import dataclasses
import html
import random
import re
from collections import Counter
from typing import Any, Callable, Optional, Protocol

from rich.console import Console
from rich.panel import Panel
from rich.text import Text

from lms_interface.quiz_cleanup import (
    MANUAL_QUESTION_TYPES,
    LoadedQuiz,
    QuestionSpec,
    _fmt_points,
    _same_points,
    answer_is_graded,
    current_answers,
)

# --------------------------------------------------------------------------
# Queue
# --------------------------------------------------------------------------


@dataclasses.dataclass
class GradeItem:
    student: str
    user_id: int
    attempt: Optional[int]
    spec: QuestionSpec
    answer: dict[str, Any]
    # What Canvas should currently hold; updated after each write so going
    # back and re-scoring still passes the "changed since loaded" check.
    expected_points: Optional[float] = None
    expected_graded: bool = False
    scored: Optional[float] = None  # score given this session
    comment: str = ""

    @property
    def done(self) -> bool:
        return self.scored is not None


def build_queue(
    loaded: LoadedQuiz,
    *,
    regrade: bool = False,
    rng: Optional[random.Random] = None,
) -> dict[str, list[GradeItem]]:
    """Group essay/file-upload answers by question column, variants kept together.

    Within each question the student order is shuffled independently (pass a
    seeded ``rng`` to reproduce an order). Variants stay grouped so the
    question text only changes when the variant does.
    """
    rng = rng or random.Random()
    by_slot: dict[str, list[GradeItem]] = {}
    for label, user_id, chosen in loaded.attempts:
        for answer in chosen["submission_data"]:
            spec = loaded.catalog.specs.get(int(answer.get("question_id")))
            if spec is None or spec.question_type not in MANUAL_QUESTION_TYPES:
                continue
            graded = answer_is_graded(answer)
            if graded and not regrade:
                continue
            points = answer.get("points")
            by_slot.setdefault(spec.slot, []).append(GradeItem(
                student=label, user_id=user_id, attempt=chosen.get("attempt"), spec=spec,
                answer=answer, expected_points=None if points is None else float(points),
                expected_graded=graded,
            ))
    slot_order = {slot: i for i, slot in enumerate(loaded.slots)}
    queue = {}
    for slot in sorted(by_slot, key=lambda s: slot_order.get(s, len(slot_order))):
        items = by_slot[slot]
        rng.shuffle(items)
        variant_order = {qid: i for i, qid in
                         enumerate(dict.fromkeys(i.spec.question_id for i in items))}
        queue[slot] = sorted(items, key=lambda i: variant_order[i.spec.question_id])
    return queue


# --------------------------------------------------------------------------
# Input parsing
# --------------------------------------------------------------------------


@dataclasses.dataclass
class Entry:
    action: str  # "score", "skip", "back", "quit", "error"
    score: float = 0.0
    comment: str = ""
    message: str = ""


_SCORE_RE = re.compile(r"^([-+]?(?:\d+\.?\d*|\.\d+))(?:\s+(.*))?$", re.S)
_SAVED_RE = re.compile(r"^#(\d+)$")


def parse_entry(raw: str, points_possible: float, saved_comments: list[str]) -> Entry:
    text = raw.strip()
    if not text:
        return Entry("skip")
    if text.casefold() in {"q", "quit"}:
        return Entry("quit")
    if text.casefold() in {"b", "back"}:
        return Entry("back")
    found = _SCORE_RE.match(text)
    if found is None:
        return Entry("error", message="Enter a score, optionally followed by a comment.")
    score = float(found.group(1))
    if score < 0 or score > points_possible + 1e-9:
        return Entry("error", message=f"Score must be between 0 and {_fmt_points(points_possible)}.")
    comment = (found.group(2) or "").strip()
    saved = _SAVED_RE.match(comment)
    if saved:
        index = int(saved.group(1))
        if not 1 <= index <= len(saved_comments):
            return Entry("error", message=f"No saved comment #{index}.")
        comment = saved_comments[index - 1]
    return Entry("score", score=score, comment=comment)


# --------------------------------------------------------------------------
# Rendering helpers
# --------------------------------------------------------------------------


def html_to_text(value: Any) -> str:
    """Readable plain text from Canvas rich-content HTML."""
    s = str(value or "")
    s = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", s)
    s = re.sub(r"(?i)<img\b[^>]*?alt=\"([^\"]+)\"[^>]*>", r"[image: \1]", s)
    s = re.sub(r"(?i)<img\b[^>]*>", "[image]", s)
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"(?i)<li\b[^>]*>", "\n• ", s)
    s = re.sub(r"(?i)</(p|div|h[1-6]|pre|tr|blockquote|ul|ol)>", "\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s).replace("\xa0", " ")
    s = re.sub(r"[ \t]+\n", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def score_summary(items: list[GradeItem]) -> str:
    counts = Counter(i.scored for i in items if i.scored is not None)
    if not counts:
        return "none yet"
    return ", ".join(f"{_fmt_points(score)}×{n}" for score, n in sorted(counts.items(), reverse=True))


# --------------------------------------------------------------------------
# Writing to Canvas
# --------------------------------------------------------------------------


class GradeWriter(Protocol):
    def save(self, item: GradeItem, score: float, comment: str) -> tuple[bool, str]:
        ...


class CanvasGradeWriter:
    """Writes one question score per call, refusing if Canvas changed underneath."""

    def __init__(self, loaded: LoadedQuiz):
        self.loaded = loaded

    def save(self, item: GradeItem, score: float, comment: str) -> tuple[bool, str]:
        quiz_submission = self.loaded.catalog.quiz_submission(item.user_id)
        if quiz_submission is None:
            return False, "no quiz submission found"
        live = current_answers(self.loaded.assignment, item.user_id, item.attempt)
        live_answer = None if live is None else live.get(item.spec.question_id)
        if live_answer is None:
            return False, f"attempt {item.attempt} no longer found"
        live_points = live_answer.get("points")
        if (answer_is_graded(live_answer) != item.expected_graded
                or not _same_points(live_points, item.expected_points)):
            return False, (
                f"changed in Canvas since loading (now {_fmt_points(live_points)}); not overwritten"
            )
        question: dict[str, Any] = {"score": score}
        if comment:
            question["comment"] = comment
        payload: dict[str, Any] = {"questions": {str(item.spec.question_id): question}}
        if item.attempt is not None:
            payload["attempt"] = item.attempt
        quiz_submission.update_score_and_comments(quiz_submissions=[payload])
        return True, "saved"


# --------------------------------------------------------------------------
# Interactive session
# --------------------------------------------------------------------------


class GradingSession:
    def __init__(
        self,
        queue: dict[str, list[GradeItem]],
        writer: GradeWriter,
        *,
        console: Optional[Console] = None,
        prompt: Callable[[str], str] = input,
        speedgrader_url: Optional[Callable[[GradeItem], str]] = None,
    ):
        self.queue = queue
        self.writer = writer
        self.console = console or Console()
        self.prompt = prompt
        self.speedgrader_url = speedgrader_url
        self.saved_comments: dict[str, list[str]] = {}

    # -- question picker ---------------------------------------------------

    def remaining(self, slot: str) -> int:
        return sum(not i.done for i in self.queue[slot])

    def choose_question(self) -> Optional[str]:
        open_slots = [s for s in self.queue if self.remaining(s)]
        if not open_slots:
            self.console.print("Nothing left to grade.")
            return None
        self.console.print()
        for n, slot in enumerate(open_slots, start=1):
            spec = self.queue[slot][0].spec
            kind = "essay" if spec.question_type == "essay_question" else "file upload"
            variants = len({i.spec.question_id for i in self.queue[slot]})
            extra = f", {variants} variants" if variants > 1 else ""
            self.console.print(
                f"  {n}. {slot} {spec.name} ({kind}, {_fmt_points(spec.points_possible)} pts"
                f"{extra}): {self.remaining(slot)} to grade",
                markup=False, highlight=False,
            )
        while True:
            raw = self.prompt("Question number (q to quit): ").strip()
            if raw.casefold() in {"q", "quit", ""}:
                return None
            if raw.isdigit() and 1 <= int(raw) <= len(open_slots):
                return open_slots[int(raw) - 1]
            if raw.upper() in open_slots:
                return raw.upper()

    def run(self, slot: Optional[str] = None) -> None:
        try:
            self._run(slot)
        except (KeyboardInterrupt, EOFError):
            self.console.print("\nStopped. Every score entered so far is already saved in Canvas.")

    def _run(self, slot: Optional[str]) -> None:
        if slot is not None:
            if slot.upper() not in self.queue:
                self.console.print(f"{slot} has nothing to grade.")
                return
            self.grade_question(slot.upper())
            return
        while (chosen := self.choose_question()) is not None:
            self.grade_question(chosen)

    # -- grading one question ----------------------------------------------

    def _show_question(self, item: GradeItem) -> None:
        spec = item.spec
        title = f"{spec.slot} · {spec.name} · {_fmt_points(spec.points_possible)} pts"
        body = Text(html_to_text(spec.text) or "(no question text)")
        self.console.print(Panel(body, title=Text(title), title_align="left", border_style="cyan"))

    def _show_item(self, slot: str, index: int) -> None:
        items = self.queue[slot]
        item = items[index]
        done = sum(i.done for i in items)
        header = (f"{item.student} · {index + 1}/{len(items)} · graded this session: {done} "
                  f"({score_summary(items)})")
        answer_text = html_to_text(item.answer.get("text"))
        attachments = item.answer.get("attachment_ids") or []
        if attachments:
            answer_text += f"\n\n[{len(attachments)} attachment(s); open in SpeedGrader]"
        body = Text(answer_text or "(no answer)", style="" if answer_text else "dim italic")
        subtitle = None
        if item.done:
            subtitle = f"scored {_fmt_points(item.scored)}" + (f": {item.comment}" if item.comment else "")
        elif item.expected_graded:
            subtitle = f"currently {_fmt_points(item.expected_points)}"
        self.console.print(Panel(body, title=Text(header), title_align="left",
                                 subtitle=Text(subtitle) if subtitle else None,
                                 subtitle_align="left", border_style="green" if item.done else "white"))
        if self.speedgrader_url and (attachments or "[image" in answer_text):
            self.console.print(f"  SpeedGrader: {self.speedgrader_url(item)}", markup=False, highlight=False)
        comments = self.saved_comments.get(slot, [])
        if comments:
            self.console.print("  Saved comments:", style="dim")
            for n, comment in enumerate(comments, start=1):
                self.console.print(f"    #{n} {comment}", markup=False, highlight=False, style="dim")

    @staticmethod
    def _next_open(items: list[GradeItem], start: int) -> int:
        """Moving forward skips answers already graded; going back does not."""
        return next((i for i in range(start, len(items)) if not items[i].done), len(items))

    def grade_question(self, slot: str) -> None:
        items = self.queue[slot]
        comments = self.saved_comments.setdefault(slot, [])
        index = self._next_open(items, 0)
        shown_variant = None
        while 0 <= index < len(items):
            item = items[index]
            if item.spec.question_id != shown_variant:
                self._show_question(item)
                shown_variant = item.spec.question_id
            self._show_item(slot, index)
            entry = parse_entry(
                self.prompt(f"Score (0-{_fmt_points(item.spec.points_possible)}) [comment]: "),
                item.spec.points_possible, comments,
            )
            if entry.action == "quit":
                break
            if entry.action == "error":
                self.console.print(entry.message, style="red", markup=False)
                continue
            if entry.action == "back":
                index = max(index - 1, 0)
                continue
            if entry.action == "skip":
                index = self._next_open(items, index + 1)
                continue
            try:
                ok, message = self.writer.save(item, entry.score, entry.comment)
            except Exception as exc:  # keep the session alive; the answer stays ungraded
                ok, message = False, f"Canvas error: {exc}"
            if not ok:
                self.console.print(f"Not saved: {message}", style="red", markup=False)
                index = self._next_open(items, index + 1)
                continue
            item.scored, item.comment = entry.score, entry.comment
            item.expected_points, item.expected_graded = entry.score, True
            if entry.comment and entry.comment not in comments:
                comments.append(entry.comment)
            self.console.print(f"Saved {_fmt_points(entry.score)}.", style="green")
            index = self._next_open(items, index + 1)
        left = self.remaining(slot)
        self.console.print(
            f"{slot}: {sum(i.done for i in items)} graded this session "
            f"({score_summary(items)}), {left} still ungraded."
        )

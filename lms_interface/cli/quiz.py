"""``quiz`` commands: export, check, fix, and hand-grade Classic Quizzes."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from lms_interface.cli._common import (
    add_action,
    add_canvas_args,
    add_group,
    add_quiz_target_args,
    add_write_args,
    check_write_args,
    confirm,
    connect,
)

log = logging.getLogger("lms_interface.cli")


def register(subparsers) -> None:
    actions = add_group(subparsers, "quiz", help="Classic Quiz results and grading")

    results = add_action(
        actions,
        "results",
        _results,
        help="Export the student-analysis report as CSV (Likert answers numbered)",
    )
    add_canvas_args(results)
    add_quiz_target_args(results)
    results.add_argument(
        "--output", type=Path, help="CSV file to write (default: print to stdout)"
    )

    check = add_action(
        actions,
        "check",
        _check,
        help="Find answers marked wrong that match within tolerance",
        description=(
            "Report answers Canvas marked incorrect that are formatting variants of\n"
            "a correct answer (float tolerance, leading zeros, list order, units).\n"
            "Add --apply to raise those question scores in Canvas."
        ),
        epilog=(
            "examples:\n"
            "  lms-interface-helper quiz check --course-id 123 --quiz-id 45\n"
            "  lms-interface-helper quiz check --course-id 123 --quiz-id 45 --apply"
        ),
    )
    add_canvas_args(check)
    add_quiz_target_args(check)
    add_write_args(check)
    check.add_argument("--output", type=Path, help="Also write findings to this CSV")
    check.add_argument(
        "--rel-tol",
        type=float,
        default=1e-3,
        help="Relative tolerance for non-integer answers",
    )
    check.add_argument(
        "--unordered-lists",
        action="store_true",
        help="Accept list answers in any order",
    )
    check.add_argument(
        "--show-handled",
        action="store_true",
        help="Also list matches already scored at or above the fix",
    )

    grade = add_action(
        actions,
        "grade",
        _grade,
        help="Interactively hand-grade one question across all students",
        description=(
            "Step through students' answers for one question in random order.\n"
            "Each score is saved to Canvas as you enter it."
        ),
    )
    add_canvas_args(grade)
    add_quiz_target_args(grade)
    grade.add_argument(
        "--question", help="Question column to grade, e.g. Q21 (default: choose)"
    )
    grade.add_argument(
        "--regrade", action="store_true", help="Include answers already graded"
    )


def _quiz_id(course, args: argparse.Namespace) -> int:
    if args.quiz_id is not None:
        return args.quiz_id
    quiz_id = getattr(course.course.get_assignment(args.assignment_id), "quiz_id", None)
    if quiz_id is None:
        from lms_interface.cli._common import CLIError

        raise CLIError(f"Assignment {args.assignment_id} is not a Classic Quiz")
    return quiz_id


def _results(args: argparse.Namespace) -> None:
    from lms_interface.quiz_reports import get_quiz_results

    course = connect(args)
    count = get_quiz_results(course, _quiz_id(course, args), args.output)
    if args.output:
        log.info("Exported %d response rows to %s", count, args.output)


def _check(args: argparse.Namespace) -> None:
    from lms_interface.quiz_cleanup import (
        Tolerance,
        apply_fixes,
        collect_quiz_cleanup,
        format_plan,
        format_report,
        plan_fixes,
        write_findings_csv,
    )

    check_write_args(args)
    report = collect_quiz_cleanup(
        connect(args),
        quiz_id=args.quiz_id,
        assignment_id=args.assignment_id,
        tol=Tolerance(rel_tol=args.rel_tol, unordered_lists=args.unordered_lists),
    )
    print(format_report(report, show_handled=args.show_handled))
    if args.output:
        rows = write_findings_csv(report, args.output)
        log.info("Wrote %d finding rows to %s", rows, args.output)
    fixes = plan_fixes(report)
    print()
    print(format_plan(report, fixes))
    if not fixes:
        return
    if not args.apply:
        print("Preview only; rerun with --apply to write these scores.")
        return
    if not confirm(args, "Write these scores to Canvas?"):
        return
    result = apply_fixes(report, fixes)
    print(
        f"Updated {result.questions_updated} question scores for "
        f"{result.students_updated} students."
    )
    for line in result.skipped:
        print(f"  skipped: {line}")
    for line in result.failed:
        print(f"  FAILED: {line}")
    if result.failed:
        sys.exit(1)


def _grade(args: argparse.Namespace) -> None:
    from lms_interface.quiz_cleanup import load_quiz
    from lms_interface.quiz_grader import CanvasGradeWriter, GradingSession, build_queue

    course = connect(args)
    loaded = load_quiz(course, quiz_id=args.quiz_id, assignment_id=args.assignment_id)
    queue = build_queue(loaded, regrade=args.regrade)
    base_url = course.canvas_interface.canvas_url.rstrip("/")

    def speedgrader_url(item):
        return (
            f"{base_url}/courses/{args.course_id}/gradebook/speed_grader"
            f"?assignment_id={loaded.assignment.id}&student_id={item.user_id}"
        )

    env = "PROD" if args.prod else "dev"
    print(
        f"Grading {loaded.quiz.title} ({env}); "
        "scores are saved to Canvas as you enter them."
    )
    GradingSession(
        queue, CanvasGradeWriter(loaded), speedgrader_url=speedgrader_url
    ).run(args.question)

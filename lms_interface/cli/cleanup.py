"""``cleanup`` commands: fix up submission statuses and retire assignments."""

from __future__ import annotations

import argparse

from lms_interface.cli._common import (
    CLIError,
    add_action,
    add_assignment_arg,
    add_canvas_args,
    add_group,
    add_write_args,
    check_write_args,
    confirm,
    connect,
    preview_notice,
)


def register(subparsers) -> None:
    actions = add_group(
        subparsers, "cleanup", help="Fix submission statuses and retire assignments"
    )

    missing = add_action(
        actions,
        "missing",
        _missing,
        help="Set late-policy status from due dates for unsubmitted work",
        description=(
            "For every unsubmitted, ungraded, non-excused submission:\n"
            "  due date passed -> late_policy_status=missing\n"
            "  due date future -> late_policy_status=none\n"
            "Submission-specific due dates (overrides) are respected."
        ),
        epilog=(
            "examples:\n"
            "  lms-interface-helper cleanup missing --course-id 123\n"
            "  lms-interface-helper cleanup missing --course-id 123 --apply --prod"
        ),
    )
    add_canvas_args(missing)
    add_write_args(missing)
    add_assignment_arg(missing, required=False, help="Only process this assignment")
    missing.add_argument(
        "--limit", type=int, help="Only process the first N students (trial runs)"
    )
    missing.add_argument(
        "--include-unpublished",
        action="store_true",
        help="Also process unpublished assignments",
    )
    missing.add_argument(
        "--clear-placeholder-grades",
        action="store_true",
        help="Clear stale 0/Incomplete grades on future-due, contentless submissions",
    )
    missing.add_argument(
        "--no-force-clear-stale-missing",
        action="store_true",
        help="Don't re-write status=none when Canvas still reports missing=True",
    )
    missing.add_argument(
        "--plain-output",
        action="store_true",
        help="Disable the live terminal view",
    )

    deprecate = add_action(
        actions,
        "deprecate",
        _deprecate,
        help="Rename an assignment '(deprecated)' and close it now",
    )
    add_canvas_args(deprecate)
    add_write_args(deprecate)
    add_assignment_arg(deprecate)


def _missing(args: argparse.Namespace) -> None:
    from lms_interface.cleanup import cleanup_missing_by_due_date
    from lms_interface.cleanup_missing_ui import CleanupMissingReporter

    check_write_args(args)
    if args.limit is not None and args.limit < 1:
        raise CLIError("--limit must be >= 1")
    if args.apply and not confirm(args, "Update late-policy statuses?"):
        return
    course = connect(args)
    reporter = CleanupMissingReporter(live=False if args.plain_output else None)
    try:
        cleanup_missing_by_due_date(
            course,
            dry_run=not args.apply,
            include_unpublished=args.include_unpublished,
            assignment_id=args.assignment_id,
            limit=args.limit,
            force_clear_stale_missing=not args.no_force_clear_stale_missing,
            clear_placeholder_grade=args.clear_placeholder_grades,
            reporter=reporter,
        )
    finally:
        reporter.close()
    if not args.apply:
        preview_notice()


def _deprecate(args: argparse.Namespace) -> None:
    from lms_interface.cleanup import deprecate_assignment

    check_write_args(args)
    course = connect(args)
    new_name = deprecate_assignment(course, args.assignment_id, dry_run=True)
    print(f"Would rename to {new_name!r} and set due/lock dates to now.")
    if not args.apply:
        preview_notice()
        return
    if confirm(args, "Deprecate this assignment?"):
        deprecate_assignment(course, args.assignment_id)
        print(f"Deprecated assignment {args.assignment_id}.")

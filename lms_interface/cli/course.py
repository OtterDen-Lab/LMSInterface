"""``course`` commands: course-wide planning and housekeeping."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from lms_interface.cli._common import (
    CLIError,
    add_action,
    add_canvas_args,
    add_group,
    add_write_args,
    check_write_args,
    confirm,
    connect,
    preview_notice,
)

log = logging.getLogger("lms_interface.cli")


def register(subparsers) -> None:
    actions = add_group(
        subparsers, "course", help="Course planning and housekeeping"
    )

    plan = add_action(
        actions,
        "plan",
        _plan,
        help="Build a course calendar from a YAML plan; optionally publish it",
        description=(
            "Generate calendar HTML/JSON and assignment plans from a course-plan YAML.\n"
            "Local files are always written. Add --course-id to preview Canvas\n"
            "publishing, and --apply to actually publish."
        ),
        epilog=(
            "examples:\n"
            "  lms-interface-helper course plan --plan course_plans/cst334.yaml\n"
            "  lms-interface-helper course plan --plan cst334.yaml --course-id 123 \\\n"
            "      --attendance --assignments            # preview Canvas changes\n"
            "  ... --apply --prod                        # publish to production"
        ),
    )
    plan.add_argument("--plan", type=Path, required=True, help="Course plan YAML")
    plan.add_argument(
        "--output-dir",
        type=Path,
        default=Path("build/course_plan"),
        help="Directory for generated calendar files",
    )
    add_canvas_args(plan, required=False)
    add_write_args(plan)
    pub = plan.add_argument_group("what to publish (requires --course-id)")
    pub.add_argument(
        "--weekly-slides",
        action="store_true",
        help="Create/reuse Week modules and link weekly slides",
    )
    pub.add_argument(
        "--attendance",
        action="store_true",
        help="Create/update attendance check-in quizzes",
    )
    pub.add_argument(
        "--assignments",
        action="store_true",
        help="Create/update generated assignments from YAML rules",
    )
    pub.add_argument("--page-title", help="Override the schedule page title")
    pub.add_argument(
        "--module-name",
        default="Course Schedule",
        help="Module that links the schedule page",
    )
    pub.add_argument(
        "--weekly-module-template",
        help="Weekly module name template, e.g. 'Week {week_number}'",
    )

    folders = add_action(
        actions,
        "delete-empty-folders",
        _delete_empty_folders,
        help="Delete empty course file folders",
    )
    add_canvas_args(folders)
    add_write_args(folders)


def _plan(args: argparse.Namespace) -> None:
    from lms_interface.course_plan import build_course_calendar

    check_write_args(args)
    extras = args.weekly_slides or args.attendance or args.assignments
    publishing = args.course_id is not None
    if (extras or args.apply) and not publishing:
        raise CLIError("--course-id is required to publish to Canvas")
    course = connect(args) if publishing else None
    dry_run = not args.apply
    if args.apply and not confirm(args, "Publish course plan to Canvas?"):
        dry_run = True

    result = build_course_calendar(
        plan_path=args.plan,
        output_dir=args.output_dir,
        publish=publishing,
        publish_weekly_slides=args.weekly_slides,
        publish_attendance_quizzes=args.attendance,
        publish_assignments=args.assignments,
        dry_run=dry_run,
        canvas_course=course,
        page_title_override=args.page_title,
        module_name=args.module_name,
        weekly_module_template_override=args.weekly_module_template,
    )
    log.info("Generated outputs:")
    for name, path in result.output_paths.items():
        log.info("  %s: %s", name, path)
    for warning in result.warnings:
        log.warning("  - %s", warning)
    if result.publish_result is not None:
        log.info("Canvas actions%s:", " (preview)" if dry_run else "")
        for action in result.publish_result["actions"]:
            log.info("  - %s", action)
        if dry_run:
            preview_notice()


def _delete_empty_folders(args: argparse.Namespace) -> None:
    from lms_interface.cleanup import delete_empty_folders

    check_write_args(args)
    course = connect(args)
    preview = delete_empty_folders(course, dry_run=True)
    print(f"{preview['deleted']} empty folders, {preview['kept']} non-empty.")
    if not args.apply:
        preview_notice()
        return
    if preview["deleted"] and confirm(args, "Delete empty folders?"):
        stats = delete_empty_folders(course)
        print(f"Deleted {stats['deleted']} folders.")

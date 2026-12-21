"""``peer-eval`` commands: team peer-evaluation grades from a Google Sheet."""

from __future__ import annotations

import argparse
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

from lms_interface.cli._common import (
    CLIError,
    add_action,
    add_assignment_arg,
    add_canvas_args,
    add_google_args,
    add_group,
    add_write_args,
    check_write_args,
)

_PREVIEW_ONLY = dict(
    class_name=None,
    project_name=None,
    sheet_url=None,
    input_csv=None,
    weeks_back=None,
    start_date=None,
    end_date=None,
    timezone=None,
)


def register(subparsers) -> None:
    from lms_interface.peer_evaluation import DEFAULT_SHEET

    actions = add_group(
        subparsers,
        "peer-eval",
        help="Team peer-evaluation grades from the Google Sheet",
        description=(
            "Import team peer evaluations, match names to the roster, and grade.\n"
            "  preview  download responses and write a reviewable plan to --work-dir\n"
            "  push     publish the saved plan (add --prod to retarget a dev preview)"
        ),
    )

    preview = add_action(
        actions,
        "preview",
        _preview,
        help="Download responses and write a reviewable grading plan",
        epilog=(
            "example:\n"
            "  lms-interface-helper peer-eval preview --course-id 123 \\\n"
            "      --assignment-id 456 --work-dir ./peer-eval-pa3 \\\n"
            "      --class-name 'CST334 (online)' --google-client-secret client.json"
        ),
    )
    push = add_action(
        actions,
        "push",
        _push,
        help="Publish the saved plan to Canvas",
        description=(
            "Recheck the roster and current grades, show the changes, and (with\n"
            "--apply) replace grades after confirmation. With --prod on a plan\n"
            "previewed against dev, the plan is rebuilt from the saved snapshot\n"
            "and names.yaml against the production roster."
        ),
    )
    for parser in (preview, push):
        add_canvas_args(parser)
        add_assignment_arg(parser, help="Destination Canvas assignment ID")
        parser.add_argument(
            "--work-dir", type=Path, required=True, help="Workspace directory"
        )
        parser.add_argument(
            "--names-file",
            type=Path,
            help="Reviewed names.yaml (default: the workspace's names.yaml)",
        )

    sel = preview.add_argument_group("response selection")
    sel.add_argument("--class-name", required=True, help="The form's class label")
    sel.add_argument("--project-name", help="Project label, if the window has several")
    src = sel.add_mutually_exclusive_group()
    src.add_argument(
        "--sheet-url", default=DEFAULT_SHEET, help="Spreadsheet URL including gid"
    )
    src.add_argument("--input-csv", type=Path, help="Read a downloaded CSV instead")
    sel.add_argument(
        "--weeks-back", type=float, help="Rolling window in weeks (default 3)"
    )
    sel.add_argument("--start-date", help="Inclusive start date YYYY-MM-DD")
    sel.add_argument("--end-date", help="Inclusive end date YYYY-MM-DD")
    sel.add_argument("--timezone", help="IANA timezone (CSV default America/Los_Angeles)")
    add_google_args(preview, token_default=None)
    preview.set_defaults(push=False, apply=False, yes=False)

    add_write_args(push)
    push.set_defaults(
        push=True,
        google_client_secret=None,
        google_token_path=None,
        google_oauth_port=8765,
        **_PREVIEW_ONLY,
    )


def _run(args: argparse.Namespace) -> None:
    from lms_interface.peer_evaluation import run

    try:
        run(args)
    except (ValueError, OSError, ZoneInfoNotFoundError) as exc:
        raise CLIError(str(exc)) from exc


def _preview(args: argparse.Namespace) -> None:
    _run(args)


def _push(args: argparse.Namespace) -> None:
    check_write_args(args)
    _run(args)

"""``download`` commands: pull submissions and feedback to local disk."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from lms_interface.cli._common import (
    CLIError,
    add_action,
    add_assignment_arg,
    add_canvas_args,
    add_group,
    connect,
)

log = logging.getLogger("lms_interface.cli")


def register(subparsers) -> None:
    actions = add_group(
        subparsers, "download", help="Download submissions or feedback (read-only)"
    )

    submissions = add_action(
        actions,
        "submissions",
        _submissions,
        help="Download each student's latest submission attachments",
        description=(
            "Save the latest attempt's attachments to OUTPUT_DIR/<canvas user id>/."
        ),
    )
    feedback = add_action(
        actions,
        "feedback",
        _feedback,
        help="Export submission comments and their attachments",
        description=(
            "Write OUTPUT_DIR/feedback.csv (one row per comment attachment or\n"
            "text-only comment) and download comment attachments beside it."
        ),
    )
    for parser in (submissions, feedback):
        add_canvas_args(parser)
        add_assignment_arg(parser)
        parser.add_argument(
            "--output-dir", type=Path, required=True, help="Destination directory"
        )
        parser.add_argument(
            "--overwrite", action="store_true", help="Replace files that already exist"
        )
        parser.add_argument(
            "--limit", type=int, help="Only process the first N submissions"
        )


def _check_limit(args: argparse.Namespace) -> None:
    if args.limit is not None and args.limit < 1:
        raise CLIError("--limit must be >= 1")


def _submissions(args: argparse.Namespace) -> None:
    from lms_interface.downloads import download_assignment_submissions

    _check_limit(args)
    stats = download_assignment_submissions(
        connect(args),
        args.assignment_id,
        args.output_dir,
        overwrite=args.overwrite,
        limit=args.limit,
    )
    log.info(
        "Download summary: checked=%(submissions_checked)d "
        "attachments=%(attachments_found)d downloaded=%(downloaded)d "
        "skipped_existing=%(skipped_existing)d failed=%(failed)d",
        stats,
    )


def _feedback(args: argparse.Namespace) -> None:
    from lms_interface.downloads import download_all_feedback

    _check_limit(args)
    manifest = download_all_feedback(
        connect(args),
        args.assignment_id,
        args.output_dir,
        overwrite=args.overwrite,
        limit=args.limit,
    )
    log.info("Feedback manifest: %s", manifest)

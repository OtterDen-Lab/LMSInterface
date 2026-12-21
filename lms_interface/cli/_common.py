"""Shared argument conventions for ``lms-interface-helper`` subcommands.

Conventions every command follows:

* ``--course-id`` / ``--prod`` select the Canvas destination at run time. Dev is
  the default; nothing about the environment is stored in workspaces, so a run
  rehearsed on dev can be repeated against prod by adding ``--prod``.
* Commands that write to Canvas only preview by default. ``--apply`` performs
  the writes after a confirmation prompt; ``--yes`` skips that prompt.
* ``--output`` names a single output file, ``--output-dir`` a directory of
  generated files, and ``--work-dir`` a stateful workspace reused across steps.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("lms_interface.cli")

DEFAULT_GOOGLE_TOKEN = Path.home() / ".tokens" / "lms-interface-google-token.json"


class CLIError(Exception):
    """A user-facing error; printed without a traceback."""


class HelpFormatter(argparse.RawDescriptionHelpFormatter):
    """Keep hand-written layout; show only defaults that carry information."""

    def _get_help_string(self, action: argparse.Action) -> str:
        text = action.help or ""
        default = action.default
        if (
            "%(default)" in text
            or "default" in text.lower()
            or default in (None, False, argparse.SUPPRESS)
            or action.option_strings == []
        ):
            return text
        return f"{text} (default: %(default)s)"


def add_action(
    subparsers: Any,
    name: str,
    handler: Callable[[argparse.Namespace], Any],
    *,
    help: str,
    description: str | None = None,
    epilog: str | None = None,
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        name,
        help=help,
        description=description or help,
        epilog=epilog,
        formatter_class=HelpFormatter,
    )
    parser.set_defaults(handler=handler)
    add_debug_arg(parser)
    return parser


def add_group(
    subparsers: Any, name: str, *, help: str, description: str | None = None
) -> Any:
    parser = subparsers.add_parser(
        name,
        help=help,
        description=description or help,
        formatter_class=HelpFormatter,
    )
    actions = parser.add_subparsers(
        title="actions", dest="action", metavar="<action>", required=True
    )
    return actions


def add_debug_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--debug",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Verbose logging, including Canvas HTTP requests",
    )


def add_canvas_args(parser: argparse.ArgumentParser, *, required: bool = True) -> None:
    group = parser.add_argument_group("Canvas destination")
    group.add_argument(
        "--course-id",
        type=int,
        required=required,
        help="Canvas course ID" + ("" if required else " (needed only to touch Canvas)"),
    )
    group.add_argument(
        "--prod",
        action="store_true",
        help="Use the production Canvas instance (default: dev)",
    )


def add_write_args(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("writing to Canvas")
    group.add_argument(
        "--apply",
        action="store_true",
        help="Write changes to Canvas (default: preview only)",
    )
    group.add_argument(
        "--yes",
        action="store_true",
        help="Skip the confirmation prompt (requires --apply)",
    )


def add_assignment_arg(
    parser: argparse.ArgumentParser, *, required: bool = True, help: str | None = None
) -> None:
    parser.add_argument(
        "--assignment-id",
        type=int,
        required=required,
        help=help or "Canvas assignment ID",
    )


def add_quiz_target_args(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--quiz-id", type=int, help="Classic Quiz ID")
    group.add_argument(
        "--assignment-id", type=int, help="Assignment ID backing a Classic Quiz"
    )


def add_google_args(parser: argparse.ArgumentParser, *, token_default: Path | None) -> None:
    group = parser.add_argument_group(
        "Google authorization",
        "Paths are remembered in the workspace after first use; only paths are "
        "stored, never credential contents.",
    )
    group.add_argument(
        "--google-client-secret",
        type=Path,
        help="OAuth desktop client JSON",
    )
    group.add_argument(
        "--google-token-path",
        type=Path,
        default=token_default,
        help="Where the OAuth token is cached",
    )
    group.add_argument(
        "--google-oauth-port", type=int, default=8765, help="Local OAuth callback port"
    )


def check_write_args(args: argparse.Namespace) -> None:
    if getattr(args, "yes", False) and not getattr(args, "apply", False):
        raise CLIError("--yes requires --apply")


def destination(args: argparse.Namespace) -> str:
    env = "PROD" if args.prod else "dev"
    return f"{env} course {args.course_id}"


def connect(args: argparse.Namespace):
    """Open the Canvas course named by --course-id/--prod."""
    from lms_interface.canvas_interface import CanvasInterface

    if args.course_id is None:
        raise CLIError("--course-id is required for this command")
    return CanvasInterface(prod=args.prod).get_course(args.course_id)


def confirm(args: argparse.Namespace, question: str) -> bool:
    """Ask before writing. Returns True when the write should proceed."""
    if args.yes:
        return True
    answer = input(f"{question} [{destination(args)}] [y/N]: ")
    if answer.strip().casefold() in {"y", "yes"}:
        return True
    print("Cancelled; nothing written.")
    return False


def preview_notice() -> None:
    print("Preview only; nothing was written. Rerun with --apply to write to Canvas.")


def configure_logging(debug: bool) -> None:
    logging.basicConfig(level=logging.DEBUG if debug else logging.INFO)
    canvas_level = logging.INFO if debug else logging.WARNING
    logging.getLogger("canvasapi.requester").setLevel(canvas_level)
    logging.getLogger("canvasapi").setLevel(canvas_level)


def fail(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    sys.exit(2)

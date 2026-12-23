"""``lms-interface-helper``: Canvas helper commands, grouped by task.

Run ``lms-interface-helper <group> --help`` or
``lms-interface-helper <group> <action> --help`` for details.
"""

from __future__ import annotations

import argparse
import sys
from typing import Sequence

from lms_interface.cli import (
    cleanup,
    course,
    download,
    peer_eval,
    peer_rank,
    peer_review,
    quiz,
)
from lms_interface.cli._common import (
    CLIError,
    HelpFormatter,
    add_debug_arg,
    configure_logging,
)

EPILOG = """\
conventions:
  --course-id / --prod   Canvas destination, chosen per run (default: dev)
  --apply                commands that write to Canvas only preview without it
  --yes                  skip the confirmation prompt that --apply shows

examples:
  lms-interface-helper cleanup missing --course-id 123
  lms-interface-helper quiz check --course-id 123 --quiz-id 45 --apply
  lms-interface-helper peer-review start --course-id 123 --quiz-id 45 \\
      --source-assignment-id 67 --rubric review.yaml --work-dir ./pr
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lms-interface-helper",
        description="Canvas helper utilities for common course tasks.",
        epilog=EPILOG,
        formatter_class=HelpFormatter,
    )
    add_debug_arg(parser)
    groups = parser.add_subparsers(
        title="command groups", dest="group", metavar="<group>", required=True
    )
    for module in (course, cleanup, download, quiz, peer_review, peer_rank, peer_eval):
        module.register(groups)
    return parser


# --- Legacy command names (deprecated; remove in the next minor release) -----

_REMOVED = {
    "closed": "use `cleanup missing` (preview) to see what would change",
    "unsubmitted": "use `cleanup missing --assignment-id N` (preview)",
    "missing": "use `cleanup missing`, which works from due dates",
    "ungraded": "this only marked submissions unread and has been removed",
}

_LEGACY = {
    "plan-course": ["course", "plan"],
    "clean-folders": ["course", "delete-empty-folders"],
    "cleanup-missing": ["cleanup", "missing"],
    "deprecate": ["cleanup", "deprecate"],
    "download-submissions": ["download", "submissions"],
    "download-all-feedback": ["download", "feedback"],
    "get-quiz-results": ["quiz", "results"],
    "quiz-cleanup": ["quiz", "check"],
    "quiz-grade": ["quiz", "grade"],
    "peer-review": ["peer-review", "create"],
    "peer-review-summary": ["peer-review", "export"],
    "peer-review-workspace": ["peer-review", "start"],
    "peer-review-setup": ["peer-review", "start", "--google-forms"],
    "peer-review-finalize": ["peer-review", "finalize"],
    "peer-review-complete": ["peer-review", "finalize"],
    "peer-review-push": ["peer-review", "push"],
}

_FLAG_RENAMES = {
    "--download-dir": "--output-dir",
    "--clear-placeholder-grade": "--clear-placeholder-grades",
    "--publish-weekly-slides": "--weekly-slides",
    "--publish-attendance": "--attendance",
    "--publish-assignments": "--assignments",
    "--push": "--apply",
    "--publish": "--apply",
}


def _translate_legacy(argv: list[str]) -> list[str]:
    name, rest = argv[0], argv[1:]
    if name in _REMOVED:
        raise CLIError(f"'{name}' was removed: {_REMOVED[name]}")
    # 'peer-review' and 'peer-eval' are also new group names; only treat them as
    # legacy when no action follows.
    is_new_syntax = bool(rest) and (
        not rest[0].startswith("-") or rest[0] in {"-h", "--help"}
    )
    if name == "peer-eval" and not is_new_syntax:
        new = ["peer-eval", "push" if "--push" in rest else "preview"]
    elif name in _LEGACY and not (name == "peer-review" and is_new_syntax):
        new = list(_LEGACY[name])
        if name == "peer-review-summary" and "--work-dir" in rest:
            new = ["peer-review", "start"]
    else:
        return argv

    dry_run = "--dry-run" in rest
    yaml_flag = "--plan" if name == "plan-course" else "--rubric"
    drop = {"--dry-run"}
    if new[1] == "finalize":
        drop |= {"--course-id", "--prod"}  # finalize never touches Canvas
    out: list[str] = []
    skip_value = False
    for arg in rest:
        if skip_value:
            skip_value = False
            continue
        flag, eq, value = arg.partition("=")
        if flag in drop:
            skip_value = flag == "--course-id" and not eq
            continue
        if flag == "--yaml-path":
            flag = yaml_flag
        flag = _FLAG_RENAMES.get(flag, flag)
        if flag == "--apply" and (dry_run or name == "peer-eval"):
            continue  # old --publish --dry-run stays a preview; peer-eval needs explicit --apply
        if flag == "--apply" and "--apply" in out:
            continue
        out.append(flag + eq + value if eq else flag)
    translated = new + out
    print(
        f"warning: '{name}' is deprecated; use "
        f"`lms-interface-helper {' '.join(translated)}`. Canvas writes now "
        "require --apply.",
        file=sys.stderr,
    )
    return translated


def main(argv: Sequence[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    try:
        if args_list and not args_list[0].startswith("-"):
            args_list = _translate_legacy(args_list)
        parser = build_parser()
        args = parser.parse_args(args_list)
        configure_logging(getattr(args, "debug", False))
        args.handler(args)
    except CLIError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

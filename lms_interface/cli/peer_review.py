"""Anonymous PDF peer-review surveys and calibrated grading.

Workflow:

    create    one graded survey per PDF, randomly assigned to reviewers
    export    (optional) dump survey responses to a CSV
    start     build a grading workspace; --google-forms adds instructor forms
    finalize  import instructor forms (if any) and compute proposed grades
    push      write paper grades/feedback and participation grades to Canvas

The workspace never records dev vs. prod: every Canvas step takes
--course-id/--prod at run time, so a dev rehearsal can be pushed to prod.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

from lms_interface.cli._common import (
    CLIError,
    add_action,
    add_canvas_args,
    add_google_args,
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
        subparsers,
        "peer-review",
        help="Anonymous PDF peer-review surveys and calibrated grading",
        description=__doc__,
    )

    create = add_action(
        actions,
        "create",
        _create,
        help="Create one restricted graded survey per PDF",
        description=(
            "Allocate reviewers and create one restricted Classic graded survey per\n"
            "PDF. Every --apply run creates a NEW batch; rerunning duplicates it."
        ),
    )
    add_canvas_args(create)
    add_write_args(create)
    create.add_argument("--rubric", type=Path, required=True, help="Peer-review YAML")
    create.add_argument(
        "--source-assignment-id",
        type=int,
        help="Take PDFs from this assignment's submissions (default: YAML 'pdfs')",
    )
    create.add_argument(
        "--seed", type=int, default=0, help="Seed for the reviewer allocation"
    )

    export = add_action(
        actions,
        "export",
        _export,
        help="Export survey responses to one CSV row per response",
    )
    add_canvas_args(export)
    _add_batch_selector(export)
    export.add_argument(
        "--source-assignment-id",
        type=int,
        help="Resolve each PDF back to its submitter (downloads the PDFs)",
    )
    export.add_argument(
        "--rubric", type=Path, help="Peer-review YAML (stable question-ID columns)"
    )
    export.add_argument(
        "--output",
        type=Path,
        default=Path("peer-review-results.csv"),
        help="CSV file to write",
    )

    start = add_action(
        actions,
        "start",
        _start,
        help="Create a grading workspace (and optionally Google Forms)",
        description=(
            "Export responses, pick a calibration sample, and write\n"
            "professor-review.csv plus the selected PDFs into --work-dir.\n"
            "--google-forms also creates one Google Form per sampled PDF; it reuses\n"
            "an existing workspace, so you can add forms afterwards."
        ),
    )
    add_canvas_args(start)
    _add_batch_selector(start)
    start.add_argument("--work-dir", type=Path, required=True, help="Workspace directory")
    start.add_argument(
        "--source-assignment-id",
        type=int,
        required=True,
        help="Assignment holding the original PDF submissions",
    )
    start.add_argument("--rubric", type=Path, required=True, help="Peer-review YAML")
    start.add_argument(
        "--seed", type=int, default=0, help="Seed for sample selection and shuffling"
    )
    forms = start.add_argument_group("Google Forms")
    forms.add_argument(
        "--google-forms",
        action="store_true",
        help="Create a Google Form per sampled PDF for instructor scoring",
    )
    forms.add_argument(
        "--replace-google-forms",
        action="store_true",
        help="Trash previously created forms/folder and make fresh ones",
    )
    add_google_args(start, token_default=None)

    finalize = add_action(
        actions,
        "finalize",
        _finalize,
        help="Compute proposed grades and feedback locally (no Canvas access)",
        description=(
            "If the workspace has Google Forms, import their responses into\n"
            "professor-review.csv first. Then calibrate peer scores and write\n"
            "proposed grades, participation, and feedback files."
        ),
    )
    finalize.add_argument(
        "--work-dir", type=Path, required=True, help="Workspace directory"
    )
    finalize.add_argument(
        "--skip-forms-import",
        action="store_true",
        help="Don't import Google Forms responses even if forms exist",
    )
    add_google_args(finalize, token_default=None)

    push = add_action(
        actions,
        "push",
        _push,
        help="Write finalized grades and feedback to Canvas",
    )
    add_canvas_args(push)
    add_write_args(push)
    push.add_argument("--work-dir", type=Path, required=True, help="Workspace directory")
    push.add_argument(
        "--grades-only",
        action="store_true",
        help="Update grades without adding feedback comments again",
    )
    push.add_argument(
        "--paper-assignment-id",
        type=int,
        help="Override the workspace's paper assignment ID",
    )
    push.add_argument(
        "--participation-assignment-id",
        type=int,
        help="Override the workspace's participation assignment ID",
    )


def _add_batch_selector(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group(
        "survey batch (pick one)",
        "Any survey or assignment from the batch identifies its assignment group.",
    )
    sel = group.add_mutually_exclusive_group(required=True)
    sel.add_argument("--quiz-id", type=int, help="Any survey's Classic Quiz ID")
    sel.add_argument(
        "--assignment-id", type=int, help="Any survey's backing assignment ID"
    )
    sel.add_argument("--assignment-group-id", type=int, help="Assignment group ID")
    sel.add_argument("--assignment-group-name", help="Exact assignment group name")


def _selector(args: argparse.Namespace) -> dict:
    return {
        "assignment_id": args.assignment_id,
        "quiz_id": args.quiz_id,
        "assignment_group_id": args.assignment_group_id,
        "assignment_group_name": args.assignment_group_name,
    }


def _google_paths(args: argparse.Namespace) -> tuple[Path | None, Path]:
    from lms_interface.google_peer_review import DEFAULT_TOKEN_PATH, saved_google_auth

    saved = saved_google_auth(args.work_dir)
    secret = args.google_client_secret or (
        Path(saved["client_secret"]) if saved.get("client_secret") else None
    )
    token = args.google_token_path or (
        Path(saved["token_path"]) if saved.get("token_path") else DEFAULT_TOKEN_PATH
    )
    return secret, token


def _create(args: argparse.Namespace) -> None:
    from lms_interface.peer_review import create_peer_reviews

    check_write_args(args)
    create_peer_reviews(
        connect(args),
        config_path=args.rubric,
        source_assignment_id=args.source_assignment_id,
        seed=args.seed,
        dry_run=not args.apply,
        confirm=lambda _plan: confirm(args, "Create these peer-review surveys?"),
    )
    if not args.apply:
        preview_notice()


def _export(args: argparse.Namespace) -> None:
    from lms_interface.peer_review import export_peer_review_summary

    count = export_peer_review_summary(
        connect(args),
        output_path=args.output,
        source_assignment_id=args.source_assignment_id,
        rubric_config_path=args.rubric,
        **_selector(args),
    )
    log.info("Exported %d peer-review response rows to %s", count, args.output)


def _start(args: argparse.Namespace) -> None:
    from lms_interface.peer_review import create_peer_review_workspace

    if args.replace_google_forms and not args.google_forms:
        raise CLIError("--replace-google-forms requires --google-forms")
    exists = (args.work_dir / "peer-review-workspace.yaml").exists()
    if exists and args.google_forms:
        log.info("Reusing existing workspace at %s", args.work_dir)
    else:
        create_peer_review_workspace(
            connect(args),
            work_dir=args.work_dir,
            course_id=args.course_id,
            source_assignment_id=args.source_assignment_id,
            rubric_config_path=args.rubric,
            seed=args.seed,
            **_selector(args),
        )
        log.info("Created peer-review workspace at %s", args.work_dir)
    if not args.google_forms:
        print(
            f"Next: score {args.work_dir / 'professor-review.csv'}, then run "
            "`peer-review finalize`."
        )
        return

    from lms_interface.google_peer_review import create_forms

    secret, token = _google_paths(args)
    if secret is None:
        raise CLIError("--google-client-secret is required to create Google Forms")
    manifest = create_forms(
        args.work_dir,
        secret,
        token,
        args.google_oauth_port,
        replace=args.replace_google_forms,
    )
    data = json.loads(manifest.read_text())
    log.info("Google Drive folder: %s", data["folder"].get("webViewLink", ""))
    for entry in data["forms"]:
        log.info("  %s: %s", entry["pdf_id"], entry.get("responder_uri", ""))
    print("Next: fill in the forms, then run `peer-review finalize`.")


def _finalize(args: argparse.Namespace) -> None:
    from lms_interface.peer_review import finalize_peer_review_workspace

    forms_manifest = args.work_dir / "google-peer-review-forms.json"
    if forms_manifest.exists() and not args.skip_forms_import:
        from lms_interface.google_peer_review import import_forms

        secret, token = _google_paths(args)
        if secret is None:
            raise CLIError(
                "This workspace uses Google Forms; pass --google-client-secret "
                "(or --skip-forms-import to use professor-review.csv as is)"
            )
        imported = import_forms(args.work_dir, secret, token, args.google_oauth_port)
        log.info("Imported %d completed Google Forms", imported)
    paths = finalize_peer_review_workspace(args.work_dir)
    log.info("Finalized peer-review workspace at %s", args.work_dir)
    for name, path in paths.items():
        log.info("  %s: %s", name, path)


def _push(args: argparse.Namespace) -> None:
    import yaml

    from lms_interface.peer_review import push_peer_review_workspace

    check_write_args(args)
    overrides = {
        "paper_assignment_id": args.paper_assignment_id,
        "peer_review_participation_assignment_id": args.participation_assignment_id,
    }
    if any(v is not None for v in overrides.values()):
        config_path = args.work_dir / "peer-review-workspace.yaml"
        config = yaml.safe_load(config_path.read_text())
        push_cfg = config.setdefault("canvas_push", {})
        push_cfg.update({k: v for k, v in overrides.items() if v is not None})
        config_path.write_text(yaml.safe_dump(config, sort_keys=False))

    course = connect(args)
    include_comments = not args.grades_only
    planned = push_peer_review_workspace(
        course, args.work_dir, push=False, include_comments=include_comments
    )
    what = "paper grades" + ("" if args.grades_only else " with feedback")
    print(
        f"{planned['paper_grades_and_comments']} {what}, "
        f"{planned['participation_grades']} participation grades."
    )
    if not args.apply:
        preview_notice()
        return
    if not confirm(args, "Write these grades to Canvas?"):
        return
    result = push_peer_review_workspace(
        course, args.work_dir, push=True, include_comments=include_comments
    )
    print(f"Wrote {result['written']} Canvas submission updates.")

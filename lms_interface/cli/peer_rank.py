"""Ranking-based peer review through per-student Google Forms.

Workflow:

    start     download PDFs, assign papers to students, pick the grader sample
    forms     create one Google Form per student and per grader (resumable)
    assign    create the Canvas screenshot assignment and comment form links
    finalize  import form responses and compute proposed grades (local only)
    push      write paper grades/feedback and review grades to Canvas

Students only rank papers; graders (instructor/TA) also score their sample
0-100, which sets the grade scale. Grader scores are never shown to students.
The workspace never records dev vs. prod; pass --course-id/--prod per run.
"""

from __future__ import annotations

import argparse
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
        "peer-rank",
        help="Ranking-based peer review via per-student Google Forms",
        description=__doc__,
    )

    start = add_action(
        actions,
        "start",
        _start,
        help="Create a ranking workspace from an assignment's PDF submissions",
    )
    add_canvas_args(start)
    start.add_argument(
        "--work-dir", type=Path, required=True, help="Workspace directory"
    )
    start.add_argument(
        "--source-assignment-id",
        type=int,
        required=True,
        help="Assignment holding the PDF submissions (also receives paper grades)",
    )
    start.add_argument("--rubric", type=Path, required=True, help="Ranking rubric YAML")
    start.add_argument(
        "--seed", type=int, default=0, help="Seed for assignment and sample"
    )

    forms = add_action(
        actions,
        "forms",
        _forms,
        help="Create (or finish creating) the Google Forms",
        description=(
            "Uploads the papers to a Drive folder and creates one form per student\n"
            "and per grader. Safe to rerun: finished forms are skipped.\n"
            "--pdf-id adds extra grader forms for papers outside the sample."
        ),
    )
    forms.add_argument(
        "--work-dir", type=Path, required=True, help="Workspace directory"
    )
    forms.add_argument(
        "--share",
        default="anyone",
        help="Who can open the PDFs: 'anyone' with the link, or a Workspace domain",
    )
    forms.add_argument(
        "--pdf-id",
        action="append",
        default=[],
        help="Extra paper for the graders to score (repeatable)",
    )
    add_google_args(forms, token_default=None)

    assign = add_action(
        actions,
        "assign",
        _assign,
        help="Create the Canvas review assignment and comment each student's link",
    )
    add_canvas_args(assign)
    add_write_args(assign)
    assign.add_argument(
        "--work-dir", type=Path, required=True, help="Workspace directory"
    )
    assign.add_argument("--due-at", help="ISO due date for the review assignment")
    assign.add_argument("--lock-at", help="ISO lock date for the review assignment")
    assign.add_argument(
        "--publish", action="store_true", help="Publish the assignment immediately"
    )
    assign.add_argument(
        "--links-only",
        action="store_true",
        help="Reuse the existing assignment; only post form-link comments",
    )

    finalize = add_action(
        actions,
        "finalize",
        _finalize,
        help="Import responses and compute proposed grades (no Canvas access)",
    )
    finalize.add_argument(
        "--work-dir", type=Path, required=True, help="Workspace directory"
    )
    finalize.add_argument(
        "--skip-import",
        action="store_true",
        help="Use rankings.csv/grader-scores.csv as they are",
    )
    add_google_args(finalize, token_default=None)

    push = add_action(
        actions, "push", _push, help="Write grades and feedback to Canvas"
    )
    add_canvas_args(push)
    add_write_args(push)
    push.add_argument(
        "--work-dir", type=Path, required=True, help="Workspace directory"
    )
    push.add_argument(
        "--grades-only",
        action="store_true",
        help="Update grades without adding feedback comments again",
    )


def _google_paths(args: argparse.Namespace) -> tuple[Path, Path]:
    from lms_interface.google_peer_rank import saved_auth
    from lms_interface.google_peer_review import DEFAULT_TOKEN_PATH

    saved = saved_auth(args.work_dir)
    secret = args.google_client_secret or (
        Path(saved["client_secret"]) if saved.get("client_secret") else None
    )
    token = args.google_token_path or (
        Path(saved["token_path"]) if saved.get("token_path") else DEFAULT_TOKEN_PATH
    )
    if secret is None:
        raise CLIError("--google-client-secret is required the first time")
    return secret, token


def _start(args: argparse.Namespace) -> None:
    from lms_interface.peer_rank import create_rank_workspace
    from lms_interface.peer_review import load_source_documents

    course = connect(args)
    documents, warnings = load_source_documents(course, args.source_assignment_id)
    for warning in warnings:
        log.warning(warning)
    reviewer_ids = sorted({int(student.user_id) for student in course.get_students()})
    config = create_rank_workspace(
        work_dir=args.work_dir,
        documents=documents,
        reviewer_ids=reviewer_ids,
        rubric_path=args.rubric,
        course_id=args.course_id,
        source_assignment_id=args.source_assignment_id,
        seed=args.seed,
    )
    print(
        f"Workspace ready: {len(documents)} papers, {len(reviewer_ids)} reviewers, "
        f"grader sample {', '.join(config['grader_sample'])}.\n"
        "Next: `peer-rank forms --work-dir ...`."
    )


def _forms(args: argparse.Namespace) -> None:
    from lms_interface.google_peer_rank import create_rank_forms

    secret, token = _google_paths(args)
    manifest = create_rank_forms(
        args.work_dir,
        secret,
        token,
        args.google_oauth_port,
        share=args.share,
        extra_grader_pdf_ids=args.pdf_id,
    )
    print(f"Drive folder: {manifest['folder'].get('webViewLink', '')}")
    for key, entry in sorted(manifest["forms"].items()):
        if entry["role"] == "grader":
            print(f"  {key}: {entry['responder_uri']}")
    print("Next: `peer-rank assign` to post the student links on Canvas.")


def _assign(args: argparse.Namespace) -> None:
    from lms_interface.google_peer_rank import form_links
    from lms_interface.peer_rank import (
        create_review_assignment,
        load_workspace,
        plan_link_comments,
        post_link_comments,
    )

    check_write_args(args)
    planned = plan_link_comments(args.work_dir, form_links(args.work_dir))
    if not planned:
        raise CLIError("No student forms yet; run `peer-rank forms` first.")
    existing = (load_workspace(args.work_dir).get("canvas") or {}).get(
        "review_assignment_id"
    )
    if args.links_only and not existing:
        raise CLIError("--links-only needs an existing review assignment")
    what = "post" if args.links_only else "create the review assignment and post"
    print(f"Would {what} {len(planned)} form-link comments.")
    if not args.apply:
        preview_notice()
        return
    if not confirm(args, "Write to Canvas?"):
        return
    course = connect(args)
    if not args.links_only:
        assignment_id = create_review_assignment(
            course,
            args.work_dir,
            due_at=args.due_at,
            lock_at=args.lock_at,
            published=args.publish,
        )
        print(f"Created review assignment {assignment_id}.")
    written = post_link_comments(course, args.work_dir, planned)
    print(f"Posted {written} form-link comments.")


def _finalize(args: argparse.Namespace) -> None:
    from lms_interface.peer_rank import finalize_rank_workspace

    if not args.skip_import:
        from lms_interface.google_peer_rank import import_rank_responses

        secret, token = _google_paths(args)
        counts = import_rank_responses(
            args.work_dir, secret, token, args.google_oauth_port
        )
        log.info(
            "Imported %d form responses; %d forms have none yet.",
            counts["responded"],
            counts["missing"],
        )
    for name, path in finalize_rank_workspace(args.work_dir).items():
        log.info("  %s: %s", name, path)
    print(
        "Review proposed-paper-grades.csv and reviewer-participation.csv "
        "(manual_override_percent and reviewer_note are editable), "
        "then `peer-rank push`."
    )


def _push(args: argparse.Namespace) -> None:
    from lms_interface.peer_rank import plan_rank_push, push_rank_grades

    check_write_args(args)
    plan = plan_rank_push(args.work_dir)
    print(
        f"{len(plan['papers'])} paper grades and {len(plan['reviewers'])} review grades"
        + ("" if args.grades_only else " with feedback")
        + "."
    )
    if not args.apply:
        preview_notice()
        return
    if not confirm(args, "Write these grades to Canvas?"):
        return
    written = push_rank_grades(
        connect(args), args.work_dir, plan, include_comments=not args.grades_only
    )
    print(f"Wrote {written} Canvas submission updates.")

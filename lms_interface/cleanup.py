"""Course-maintenance operations: missing/late status, deprecation, folders."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import canvasapi

from lms_interface.canvas_interface import CanvasCourse
from lms_interface.cleanup_missing_ui import (
    AssignmentCleanupSummary,
    CleanupMissingReporter,
)

log = logging.getLogger(__name__)


def _parse_canvas_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    if not normalized:
        return None
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _resolve_submission_due_at(
    assignment: canvasapi.assignment.Assignment,
    submission: canvasapi.submission.Submission,
) -> datetime | None:
    # Most specific: submission-specific cached due date from Canvas.
    for value in (
        getattr(submission, "cached_due_date", None),
        getattr(submission, "due_at", None),
    ):
        parsed = _parse_canvas_datetime(value)
        if parsed is not None:
            return parsed

    # Sometimes the submission includes nested assignment metadata.
    submission_assignment = getattr(submission, "assignment", None)
    if isinstance(submission_assignment, dict):
        parsed = _parse_canvas_datetime(submission_assignment.get("due_at"))
        if parsed is not None:
            return parsed
    elif submission_assignment is not None:
        parsed = _parse_canvas_datetime(getattr(submission_assignment, "due_at", None))
        if parsed is not None:
            return parsed

    # Fallback to assignment-level due date.
    return _parse_canvas_datetime(getattr(assignment, "due_at", None))


def _submission_content_signals(
    submission: canvasapi.submission.Submission,
) -> list[str]:
    signals: list[str] = []

    submission_type = (
        str(getattr(submission, "submission_type", "") or "").strip().lower()
    )
    if submission_type and submission_type not in {"none", "on_paper", "not_graded"}:
        signals.append(f"submission_type={submission_type}")

    attachments = getattr(submission, "attachments", None)
    if isinstance(attachments, list) and len(attachments) > 0:
        signals.append(f"attachments={len(attachments)}")

    body = getattr(submission, "body", None)
    if isinstance(body, str) and body.strip():
        signals.append("body")

    url = getattr(submission, "url", None)
    if isinstance(url, str) and url.strip():
        signals.append("url")

    media_comment_id = getattr(submission, "media_comment_id", None)
    if media_comment_id not in (None, "", 0):
        signals.append("media_comment")

    return signals


def _normalize_late_policy_status(value: Any) -> str:
    if value is None:
        return "none"
    return str(value).strip().lower()


def _normalize_grade(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip().lower()


def _placeholder_grade_needs_clear(submission: canvasapi.submission.Submission) -> bool:
    grade = _normalize_grade(getattr(submission, "grade", None))
    posted_grade = _normalize_grade(getattr(submission, "posted_grade", None))
    entered_grade = _normalize_grade(getattr(submission, "entered_grade", None))
    score = getattr(submission, "score", None)

    grade_tokens = {grade, posted_grade, entered_grade}
    if any(token in {"incomplete", "fail", "f"} for token in grade_tokens):
        return True
    if any(token in {"0", "0.0", "0.00"} for token in grade_tokens):
        return True

    try:
        if score is not None and float(score) == 0.0:
            return True
    except Exception:
        pass

    return False


def _submission_has_non_placeholder_grade(
    submission: canvasapi.submission.Submission,
) -> bool:
    grade = _normalize_grade(getattr(submission, "grade", None))
    posted_grade = _normalize_grade(getattr(submission, "posted_grade", None))
    entered_grade = _normalize_grade(getattr(submission, "entered_grade", None))
    score = getattr(submission, "score", None)

    grade_tokens = {grade, posted_grade, entered_grade}
    if any(
        token
        and token not in {"incomplete", "fail", "f", "0", "0.0", "0.00"}
        for token in grade_tokens
    ):
        return True

    try:
        if score is not None:
            return float(score) != 0.0
    except Exception:
        pass

    return False


def cleanup_missing_by_due_date(
    canvas_course: CanvasCourse,
    *,
    dry_run: bool = False,
    include_unpublished: bool = False,
    assignment_id: int | None = None,
    limit: int | None = None,
    force_clear_stale_missing: bool = True,
    clear_placeholder_grade: bool = False,
    now: datetime | None = None,
    reporter: CleanupMissingReporter | None = None,
) -> dict[str, int]:
    """
    Normalize late policy status for *unsubmitted* work:
      - Due date passed  -> `missing`
      - Due date future  -> `none`

    Fetches each assignment's submissions with a single paginated request.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)

    stats = {
        "assignments_considered": 0,
        "students_available": 0,
        "student_limit": limit if limit is not None else 0,
        "students_considered": 0,
        "submissions_checked": 0,
        "unsubmitted_considered": 0,
        "desired_missing": 0,
        "desired_none": 0,
        "current_missing": 0,
        "current_none": 0,
        "current_other": 0,
        "missing_flag_true": 0,
        "missing_flag_false": 0,
        "submitted_with_content": 0,
        "skipped_existing_grade": 0,
        "placeholder_without_content": 0,
        "placeholder_grade_needs_clear": 0,
        "placeholder_grade_clear_attempted": 0,
        "placeholder_grade_clear_succeeded": 0,
        "placeholder_grade_clear_failed": 0,
        "updated_to_missing": 0,
        "updated_to_none": 0,
        "forced_none_due_stale_missing_flag": 0,
        "unchanged": 0,
        "unchanged_missing": 0,
        "unchanged_none": 0,
        "unchanged_other": 0,
        "skipped_excused": 0,
        "skipped_submitted": 0,
        "skipped_no_due_date": 0,
        "errors": 0,
    }

    students = list(canvas_course.get_students(include_names=False))
    stats["students_available"] = len(students)
    if limit is not None:
        students = students[:limit]
    assignments = [
        assignment
        for assignment in canvas_course.get_assignments(
            include=["all_dates"], order_by="name"
        )
        if (assignment_id is None or assignment.id == assignment_id)
        and (include_unpublished or getattr(assignment, "published", True))
    ]

    total_assignments = len(assignments)
    if reporter is not None:
        reporter.start(
            total_assignments=total_assignments,
            total_students=stats["students_available"],
            student_limit=stats["student_limit"],
        )

    for assignment_index, assignment in enumerate(assignments, start=1):
        stats["assignments_considered"] += 1
        assignment_updates_to_missing = 0
        assignment_updates_to_none = 0
        assignment_unchanged = 0
        assignment_skipped_excused = 0
        assignment_skipped_submitted = 0
        assignment_skipped_existing_grade = 0
        assignment_skipped_no_due_date = 0
        assignment_errors = 0
        assignment_unsubmitted = 0

        assignment_name = getattr(assignment, "name", f"assignment_{assignment.id}")
        if reporter is not None:
            reporter.set_current_assignment(
                index=assignment_index,
                total=total_assignments,
                assignment_id=assignment.id,
                assignment_name=assignment_name,
            )
        else:
            log.info(
                f"[{assignment_index}/{total_assignments}] Checking assignment "
                f"{assignment.id} ({assignment_name})"
            )

        # One paginated request per assignment instead of one per student.
        try:
            submissions_by_user = {
                int(s.user_id): s for s in assignment.get_submissions()
            }
        except Exception as e:
            stats["errors"] += 1
            assignment_errors += 1
            log.warning(
                f"Skipping assignment={assignment.id}: could not list submissions ({e})"
            )
            submissions_by_user = None

        for student in students if submissions_by_user is not None else []:
            user_id = student.user_id
            stats["students_considered"] += 1
            submission = submissions_by_user.get(int(user_id))
            if submission is None:
                stats["errors"] += 1
                assignment_errors += 1
                log.warning(
                    f"Skipping assignment={assignment.id} user={user_id}: no submission record"
                )
                continue

            stats["submissions_checked"] += 1

            if bool(getattr(submission, "excused", False)):
                stats["skipped_excused"] += 1
                assignment_skipped_excused += 1
                continue

            content_signals = _submission_content_signals(submission)
            if content_signals:
                stats["skipped_submitted"] += 1
                stats["submitted_with_content"] += 1
                assignment_skipped_submitted += 1
                continue

            if _submission_has_non_placeholder_grade(submission):
                stats["skipped_existing_grade"] += 1
                assignment_skipped_existing_grade += 1
                log.debug(
                    f"Skipping assignment={assignment.id} user={user_id}: "
                    "submission already has a non-placeholder grade"
                )
                continue

            workflow_state = (
                str(getattr(submission, "workflow_state", "") or "").strip().lower()
            )
            submitted_at = getattr(submission, "submitted_at", None)
            if (
                workflow_state in {"submitted", "graded", "pending_review"}
                or submitted_at is not None
            ):
                stats["placeholder_without_content"] += 1
                log.debug(
                    f"Treating placeholder as unsubmitted for assignment={assignment.id} user={user_id}: "
                    f"workflow_state={workflow_state!r}, submitted_at={submitted_at!r}, "
                    f"submission_type={getattr(submission, 'submission_type', None)!r}"
                )

            stats["unsubmitted_considered"] += 1
            assignment_unsubmitted += 1

            due_at = _resolve_submission_due_at(assignment, submission)
            if due_at is None:
                stats["skipped_no_due_date"] += 1
                assignment_skipped_no_due_date += 1
                continue

            desired_status = "missing" if due_at <= now else "none"
            if desired_status == "missing":
                stats["desired_missing"] += 1
            else:
                stats["desired_none"] += 1

            current_status = _normalize_late_policy_status(
                getattr(submission, "late_policy_status", None)
            )
            missing_flag = bool(getattr(submission, "missing", False))
            if missing_flag:
                stats["missing_flag_true"] += 1
            else:
                stats["missing_flag_false"] += 1
            if current_status == "missing":
                stats["current_missing"] += 1
            elif current_status == "none":
                stats["current_none"] += 1
            else:
                stats["current_other"] += 1

            # Canvas can report stale `missing=True` even when late_policy_status is already
            # `none`; writing `none` again is a cheap nudge to recompute server-side state.
            if (
                force_clear_stale_missing
                and desired_status == "none"
                and current_status == "none"
                and missing_flag
            ):
                log.debug(
                    f"assignment={assignment.id} user={user_id} "
                    f"forcing late_policy_status none (stale missing flag true)"
                )
                if not dry_run:
                    submission.edit(submission={"late_policy_status": "none"})
                stats["updated_to_none"] += 1
                stats["forced_none_due_stale_missing_flag"] += 1
                assignment_updates_to_none += 1
                continue

            placeholder_grade_needs_clear = (
                desired_status == "none"
                and _placeholder_grade_needs_clear(submission)
            )
            if placeholder_grade_needs_clear:
                stats["placeholder_grade_needs_clear"] += 1

            if clear_placeholder_grade and placeholder_grade_needs_clear:
                stats["placeholder_grade_clear_attempted"] += 1
                log.debug(
                    f"assignment={assignment.id} user={user_id} "
                    f"clearing placeholder grade "
                    f"(grade={getattr(submission, 'grade', None)!r}, "
                    f"posted_grade={getattr(submission, 'posted_grade', None)!r}, "
                    f"entered_grade={getattr(submission, 'entered_grade', None)!r}, "
                    f"score={getattr(submission, 'score', None)!r})"
                )
                if not dry_run:
                    cleared = False
                    for payload in ("", None):
                        try:
                            submission.edit(
                                submission={
                                    "posted_grade": payload,
                                    "late_policy_status": "none",
                                }
                            )
                            cleared = True
                            break
                        except Exception as e:
                            log.warning(
                                f"assignment={assignment.id} user={user_id} "
                                f"failed clearing placeholder grade with payload={payload!r}: {e}"
                            )
                    if cleared:
                        stats["placeholder_grade_clear_succeeded"] += 1
                    else:
                        stats["placeholder_grade_clear_failed"] += 1
                        stats["errors"] += 1
                else:
                    stats["placeholder_grade_clear_succeeded"] += 1
                continue

            if current_status == desired_status:
                stats["unchanged"] += 1
                assignment_unchanged += 1
                if current_status == "missing":
                    stats["unchanged_missing"] += 1
                elif current_status == "none":
                    stats["unchanged_none"] += 1
                else:
                    stats["unchanged_other"] += 1
                continue

            log.debug(
                f"assignment={assignment.id} user={user_id} "
                f"due_at={due_at.isoformat()} now={now.isoformat()} "
                f"late_policy_status: {current_status} -> {desired_status}"
            )
            if not dry_run:
                submission.edit(submission={"late_policy_status": desired_status})

            if desired_status == "missing":
                stats["updated_to_missing"] += 1
                assignment_updates_to_missing += 1
            else:
                stats["updated_to_none"] += 1
                assignment_updates_to_none += 1

        summary = AssignmentCleanupSummary(
            index=assignment_index,
            total=total_assignments,
            assignment_id=assignment.id,
            assignment_name=assignment_name,
            unsubmitted=assignment_unsubmitted,
            updated_to_missing=assignment_updates_to_missing,
            updated_to_none=assignment_updates_to_none,
            unchanged=assignment_unchanged,
            skipped_excused=assignment_skipped_excused,
            skipped_submitted=assignment_skipped_submitted,
            skipped_existing_grade=assignment_skipped_existing_grade,
            skipped_no_due_date=assignment_skipped_no_due_date,
            errors=assignment_errors,
        )
        if reporter is not None:
            reporter.add_assignment_summary(summary)
        else:
            log.info(
                f"[{assignment_index}/{total_assignments}] assignment={assignment.id} summary: "
                f"unsubmitted={assignment_unsubmitted}, "
                f"updated_to_missing={assignment_updates_to_missing}, "
                f"updated_to_none={assignment_updates_to_none}, "
                f"unchanged={assignment_unchanged}, "
                f"skipped_excused={assignment_skipped_excused}, "
                f"skipped_submitted={assignment_skipped_submitted}, "
                f"skipped_existing_grade={assignment_skipped_existing_grade}, "
                f"skipped_no_due_date={assignment_skipped_no_due_date}, "
                f"errors={assignment_errors}"
            )

    if stats["placeholder_grade_needs_clear"] > 0 and not clear_placeholder_grade:
        log.warning(
            f"Detected {stats['placeholder_grade_needs_clear']} future-due "
            "placeholder submissions with stale grade values (e.g., 0/Incomplete). "
            "Re-run with --clear-placeholder-grade to clear those grades."
        )

    if reporter is not None:
        reporter.finish(stats)

    return stats


def deprecate_assignment(
    canvas_course: CanvasCourse, assignment_id: int, *, dry_run: bool = False
) -> str:
    """Rename an assignment with a "(deprecated)" suffix and close it now.

    Returns the new assignment name.
    """
    canvas_assignment = canvas_course.get_assignment(assignment_id)
    if canvas_assignment is None:
        raise ValueError(f"Assignment {assignment_id} was not found.")
    now = datetime.now(timezone.utc).isoformat()
    new_name = f"{canvas_assignment.assignment.name} (deprecated)"
    if not dry_run:
        canvas_assignment.assignment.edit(
            assignment={"name": new_name, "due_at": now, "lock_at": now}
        )
    return new_name


def delete_empty_folders(
    canvas_course: CanvasCourse, *, dry_run: bool = False
) -> dict[str, int]:
    """Delete course folders that contain no files or subfolders.

    Canvas refuses to delete non-empty folders without ``force`` (never passed),
    so a live run cannot remove content. Dry runs judge emptiness from counts.
    """
    stats = {"deleted": 0, "kept": 0}
    for folder in canvas_course.course.get_folders():
        if dry_run:
            empty = not (
                getattr(folder, "files_count", 1) or getattr(folder, "folders_count", 1)
            )
            stats["deleted" if empty else "kept"] += 1
            if empty:
                log.info("would delete %s", folder)
            continue
        try:
            folder.delete()
            stats["deleted"] += 1
            log.info("deleted %s", folder)
        except canvasapi.exceptions.BadRequest:
            stats["kept"] += 1
            log.debug("kept non-empty folder %s", folder)
    return stats

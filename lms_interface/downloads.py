"""Bulk downloads of assignment submissions and instructor feedback."""

from __future__ import annotations

import csv
import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import canvasapi
import requests

from lms_interface.canvas_interface import CanvasCourse

log = logging.getLogger(__name__)


def _safe_attachment_filename(filename: Any) -> str:
    """Return a filename that cannot escape a submission's output directory."""
    name = Path(str(filename or "submission_file")).name.replace("\x00", "").strip()
    return name if name not in {"", ".", ".."} else "submission_file"


def _attachment_download_url_for_log(url: str) -> str:
    """Describe an attachment URL without logging its potentially signed query string."""
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"


def _submission_attachments(submission: Any) -> list[dict[str, Any]]:
    """Get the latest attempt's attachments from a Canvas submission response."""
    history = getattr(submission, "submission_history", None)
    if isinstance(history, list) and history:
        latest = history[-1]
        if isinstance(latest, dict):
            attachments = latest.get("attachments")
            if isinstance(attachments, list):
                return [item for item in attachments if isinstance(item, dict)]

    attachments = getattr(submission, "attachments", None)
    if isinstance(attachments, list):
        return [item for item in attachments if isinstance(item, dict)]
    return []


def download_assignment_submissions(
    canvas_course: CanvasCourse,
    assignment_id: int,
    output_dir: Path,
    *,
    overwrite: bool = False,
    limit: int | None = None,
) -> dict[str, int]:
    """Download latest file attachments for an assignment, grouped by Canvas user ID.

    A successful course and assignment lookup confirms that the configured key can
    use the Canvas API. Individual attachment failures are recorded separately,
    which makes expired URLs or file-specific authorization problems visible.
    """
    try:
        assignment = canvas_course.get_assignment(assignment_id)
    except (canvasapi.exceptions.CanvasException, requests.RequestException) as exc:
        raise RuntimeError(
            "Could not retrieve the assignment from the Canvas API before downloading "
            "files. Verify the course ID and that the configured API key has access."
        ) from exc
    if assignment is None:
        raise ValueError(f"Assignment {assignment_id} was not found or is unavailable.")

    output_dir.mkdir(parents=True, exist_ok=True)
    stats = {
        "submissions_checked": 0,
        "attachments_found": 0,
        "downloaded": 0,
        "skipped_existing": 0,
        "failed": 0,
    }
    headers = {"Authorization": f"Bearer {canvas_course.canvas_interface.canvas_key}"}
    try:
        submissions = assignment.assignment.get_submissions(include=["submission_history"])
    except (canvasapi.exceptions.CanvasException, requests.RequestException) as exc:
        raise RuntimeError(
            "Could not list assignment submissions from the Canvas API. "
            "The API key may not have permission to view student submissions."
        ) from exc

    for submission in submissions:
        if limit is not None and stats["submissions_checked"] >= limit:
            break
        stats["submissions_checked"] += 1
        user_id = getattr(submission, "user_id", None)
        if user_id is None:
            log.warning("Skipping a submission without a Canvas user ID.")
            continue

        attachments = _submission_attachments(submission)
        stats["attachments_found"] += len(attachments)
        for attachment in attachments:
            filename = _safe_attachment_filename(attachment.get("filename"))
            url = attachment.get("url")
            if not isinstance(url, str) or not url:
                stats["failed"] += 1
                log.error("user=%s file=%s has no downloadable Canvas URL", user_id, filename)
                continue

            user_dir = output_dir / str(user_id)
            destination = user_dir / filename
            if destination.exists() and not overwrite:
                stats["skipped_existing"] += 1
                log.info("Skipping existing file user=%s path=%s", user_id, destination)
                continue
            try:
                response = requests.get(
                    url,
                    headers=headers,
                    stream=True,
                    timeout=30,
                    allow_redirects=True,
                )
                response.raise_for_status()
                user_dir.mkdir(parents=True, exist_ok=True)
                with destination.open("wb") as file_handle:
                    for chunk in response.iter_content(chunk_size=64 * 1024):
                        if chunk:
                            file_handle.write(chunk)
            except requests.RequestException as exc:
                stats["failed"] += 1
                status = getattr(getattr(exc, "response", None), "status_code", None)
                status_detail = f" status={status}" if status is not None else ""
                log.error(
                    "Download failed user=%s file=%s%s url=%s error=%s",
                    user_id,
                    filename,
                    status_detail,
                    _attachment_download_url_for_log(url),
                    exc,
                )
                continue
            except OSError as exc:
                stats["failed"] += 1
                log.error("Could not save user=%s file=%s: %s", user_id, filename, exc)
                continue

            stats["downloaded"] += 1
            log.info("Downloaded user=%s file=%s -> %s", user_id, filename, destination)

    return stats



def download_all_feedback(
    canvas_course: CanvasCourse,
    assignment_id: int,
    output_dir: Path,
    *,
    overwrite: bool = False,
    limit: int | None = None,
) -> Path:
    """Export all submission comments and their attachments to feedback.csv.

    Paths are relative to output_dir. Each attachment gets a row; text-only
    comments also get a row. Canvas user IDs are stable student identifiers.
    """
    assignment = canvas_course.get_assignment(assignment_id)
    if assignment is None:
        raise ValueError(f"Assignment {assignment_id} was not found.")
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest = output_dir / "feedback.csv"
    fields = [
        "student_id", "comment_id", "author_id", "created_at", "comment",
        "attachment_id", "filename", "path", "status",
    ]
    submissions = assignment.assignment.get_submissions(include=["submission_comments"])
    with manifest.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for index, submission in enumerate(submissions):
            if limit is not None and index >= limit:
                break
            student_id = submission.user_id
            for comment_index, comment in enumerate(
                getattr(submission, "submission_comments", []) or []
            ):
                row = {
                    "student_id": student_id,
                    "comment_id": comment.get("id", ""),
                    "author_id": comment.get("author_id", ""),
                    "created_at": comment.get("created_at", ""),
                    "comment": comment.get("comment", ""),
                }
                attachments = comment.get("attachments") or []
                if not attachments:
                    writer.writerow({**row, "status": "text_only"})
                for file_index, attachment in enumerate(attachments):
                    filename = _safe_attachment_filename(
                        attachment.get("filename") or attachment.get("display_name")
                    )
                    relative = Path(_safe_attachment_filename(student_id)) / (
                        f"comment-{comment_index}-file-{file_index}-{filename}"
                    )
                    destination = output_dir / relative
                    status = "skipped_existing"
                    path = str(relative)
                    if overwrite or not destination.exists():
                        temporary = destination.with_name(destination.name + ".part")
                        try:
                            # Comment URLs can be browser preview/lock pages.
                            # Resolve a fresh download URL through the authenticated API.
                            file_id = attachment.get("id")
                            if file_id is not None:
                                file = canvas_course.canvas_interface.canvas.get_file(
                                    file_id
                                )
                                url = file.url
                            else:
                                url = attachment.get("url")
                            if not url:
                                raise ValueError("Attachment has no download URL")
                            destination.parent.mkdir(parents=True, exist_ok=True)
                            headers = {}
                            interface = canvas_course.canvas_interface
                            if urlparse(url).netloc == urlparse(interface.canvas_url).netloc:
                                headers["Authorization"] = f"Bearer {interface.canvas_key}"
                            with requests.get(
                                url, headers=headers, stream=True, timeout=60
                            ) as response:
                                response.raise_for_status()
                                with temporary.open("wb") as output:
                                    first_chunk = True
                                    for chunk in response.iter_content(64 * 1024):
                                        if chunk:
                                            if first_chunk and not filename.lower().endswith(
                                                (".html", ".htm")
                                            ):
                                                prefix = chunk.lstrip().lower()
                                                content_type = response.headers.get(
                                                    "Content-Type", ""
                                                ).lower()
                                                if "text/html" in content_type or prefix.startswith(
                                                    (b"<!doctype html", b"<html")
                                                ):
                                                    raise ValueError(
                                                        "Canvas returned an HTML page instead of the attachment"
                                                    )
                                            first_chunk = False
                                            output.write(chunk)
                            temporary.replace(destination)
                            status = "downloaded"
                        except (
                            requests.RequestException,
                            canvasapi.exceptions.CanvasException,
                            OSError,
                            ValueError,
                        ) as exc:
                            temporary.unlink(missing_ok=True)
                            status, path = "failed", ""
                            log.error(
                                "Feedback download failed: student=%s file=%s (%s)",
                                student_id, filename, type(exc).__name__,
                            )
                    writer.writerow({
                        **row, "attachment_id": attachment.get("id", ""),
                        "filename": filename, "path": path, "status": status,
                    })
    return manifest

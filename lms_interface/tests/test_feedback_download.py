import csv
from types import SimpleNamespace
from unittest.mock import MagicMock

from lms_interface.downloads import download_all_feedback


def test_feedback_exports_text_and_downloads_attachments(tmp_path, monkeypatch):
    assignment = MagicMock()
    assignment.get_submissions.return_value = [
        SimpleNamespace(
            user_id=42,
            submission_comments=[
                {"id": 1, "comment": "Score details"},
                {"id": 2, "attachments": [
                    {"id": 3, "filename": "../scores.csv", "url": "https://example.test"}
                ]},
            ],
        )
    ]
    course = MagicMock()
    course.get_assignment.return_value.assignment = assignment
    course.canvas_interface.canvas_url = "https://example.test"
    course.canvas_interface.canvas_key = "test-key"
    course.canvas_interface.canvas.get_file.return_value.url = "https://example.test/download"
    response = MagicMock()
    response.__enter__.return_value = response
    response.headers = {"Content-Type": "text/csv"}
    response.iter_content.return_value = [b"score\n100\n"]
    monkeypatch.setattr("lms_interface.downloads.requests.get", lambda *a, **k: response)

    manifest = download_all_feedback(course, 10, tmp_path)
    with manifest.open() as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["comment"] == "Score details"
    assert rows[0]["status"] == "text_only"
    assert rows[1]["student_id"] == "42"
    assert (tmp_path / rows[1]["path"]).read_bytes() == b"score\n100\n"
    assignment.get_submissions.assert_called_once_with(include=["submission_comments"])

    download_all_feedback(course, 10, tmp_path)
    with manifest.open() as handle:
        assert list(csv.DictReader(handle))[1]["status"] == "skipped_existing"


def test_feedback_rejects_html_lock_page(tmp_path, monkeypatch):
    assignment = MagicMock()
    assignment.get_submissions.return_value = [
        SimpleNamespace(user_id=42, submission_comments=[
            {"id": 1, "attachments": [
                {"id": 3, "filename": "scores.csv", "url": "https://canvas.test/preview"}
            ]}
        ])
    ]
    course = MagicMock()
    course.get_assignment.return_value.assignment = assignment
    course.canvas_interface.canvas_url = "https://canvas.test"
    course.canvas_interface.canvas_key = "test-key"
    course.canvas_interface.canvas.get_file.return_value.url = "https://canvas.test/download"
    response = MagicMock()
    response.__enter__.return_value = response
    response.headers = {"Content-Type": "text/html"}
    response.iter_content.return_value = [b"<!DOCTYPE html><html>Javascript required"]
    get = MagicMock(return_value=response)
    monkeypatch.setattr("lms_interface.downloads.requests.get", get)
    manifest = download_all_feedback(course, 10, tmp_path)
    with manifest.open() as handle:
        row = next(csv.DictReader(handle))
    assert row["status"] == "failed"
    assert row["path"] == ""
    assert not list(tmp_path.rglob("*.part"))
    get.assert_called_once_with(
        "https://canvas.test/download",
        headers={"Authorization": "Bearer test-key"}, stream=True, timeout=60,
    )

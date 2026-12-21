from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lms_interface import cli
from lms_interface.cli import _translate_legacy, build_parser
from lms_interface.cli._common import CLIError


def _all_actions():
    parser = build_parser()
    groups = parser._subparsers._group_actions[0].choices
    for group_name, group_parser in groups.items():
        actions = group_parser._subparsers._group_actions[0].choices
        for action_name in actions:
            yield group_name, action_name


@pytest.mark.parametrize("group,action", list(_all_actions()))
def test_every_command_has_help(group, action, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main([group, action, "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert f"{group} {action}" in out
    assert "--debug" in out


def test_top_level_help_lists_groups(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    out = capsys.readouterr().out
    for group in ("course", "cleanup", "download", "quiz", "peer-review", "peer-eval"):
        assert group in out
    assert "--apply" in out


def test_peer_eval_options_are_visible_in_help(capsys):
    with pytest.raises(SystemExit):
        cli.main(["peer-eval", "preview", "--help"])
    out = capsys.readouterr().out
    assert "--class-name" in out and "--weeks-back" in out


def test_writing_commands_offer_apply_and_yes():
    parser = build_parser()
    writers = {
        ("course", "plan"),
        ("course", "delete-empty-folders"),
        ("cleanup", "missing"),
        ("cleanup", "deprecate"),
        ("quiz", "check"),
        ("peer-review", "create"),
        ("peer-review", "push"),
        ("peer-eval", "push"),
    }
    for group, action in writers:
        args = parser.parse_args([group, action, "--help"][:2] + _minimal(group, action))
        assert args.apply is False, (group, action)
        assert args.yes is False


def _minimal(group, action):
    required = {
        ("course", "plan"): ["--plan", "x.yaml"],
        ("course", "delete-empty-folders"): ["--course-id", "1"],
        ("cleanup", "missing"): ["--course-id", "1"],
        ("cleanup", "deprecate"): ["--course-id", "1", "--assignment-id", "2"],
        ("quiz", "check"): ["--course-id", "1", "--quiz-id", "2"],
        ("peer-review", "create"): ["--course-id", "1", "--rubric", "r.yaml"],
        ("peer-review", "push"): ["--course-id", "1", "--work-dir", "w"],
        ("peer-eval", "push"): [
            "--course-id", "1", "--assignment-id", "2", "--work-dir", "w"
        ],
    }
    return required[(group, action)]


def test_yes_requires_apply(capsys):
    assert cli.main(["cleanup", "missing", "--course-id", "1", "--yes"]) == 2
    assert "--yes requires --apply" in capsys.readouterr().err


def test_quiz_commands_require_exactly_one_target(capsys):
    with pytest.raises(SystemExit):
        cli.main(["quiz", "results", "--course-id", "1"])
    with pytest.raises(SystemExit):
        cli.main(
            ["quiz", "results", "--course-id", "1", "--quiz-id", "1", "--assignment-id", "2"]
        )


@pytest.mark.parametrize(
    "old,new",
    [
        (
            ["cleanup-missing", "--course-id", "1", "--dry-run"],
            ["cleanup", "missing", "--course-id", "1"],
        ),
        (
            ["download-submissions", "--course-id", "1", "--assignment-id", "2",
             "--download-dir", "out"],
            ["download", "submissions", "--course-id", "1", "--assignment-id", "2",
             "--output-dir", "out"],
        ),
        (
            ["plan-course", "--yaml-path", "p.yaml", "--publish", "--dry-run",
             "--course-id", "1", "--publish-attendance"],
            ["course", "plan", "--plan", "p.yaml", "--course-id", "1", "--attendance"],
        ),
        (
            ["peer-review", "--course-id", "1", "--yaml-path", "r.yaml"],
            ["peer-review", "create", "--course-id", "1", "--rubric", "r.yaml"],
        ),
        (
            ["peer-review-setup", "--course-id", "1", "--work-dir", "w"],
            ["peer-review", "start", "--google-forms", "--course-id", "1", "--work-dir", "w"],
        ),
        (
            ["peer-review-complete", "--course-id", "1", "--work-dir", "w", "--prod"],
            ["peer-review", "finalize", "--work-dir", "w"],
        ),
        (
            ["peer-review-push", "--course-id", "1", "--work-dir", "w", "--push"],
            ["peer-review", "push", "--course-id", "1", "--work-dir", "w", "--apply"],
        ),
        (
            ["peer-eval", "--course-id", "1", "--push"],
            ["peer-eval", "push", "--course-id", "1"],
        ),
    ],
)
def test_legacy_names_translate(old, new, capsys):
    assert _translate_legacy(old) == new
    assert "deprecated" in capsys.readouterr().err


def test_new_syntax_is_not_treated_as_legacy():
    argv = ["peer-review", "create", "--course-id", "1"]
    assert _translate_legacy(argv) == argv
    argv = ["peer-eval", "preview", "--course-id", "1"]
    assert _translate_legacy(argv) == argv


@pytest.mark.parametrize("name", ["closed", "unsubmitted", "missing", "ungraded"])
def test_removed_helpers_explain_replacement(name):
    with pytest.raises(CLIError, match="removed"):
        _translate_legacy([name])


def test_cleanup_missing_previews_by_default(monkeypatch):
    calls = {}

    def fake_cleanup(course, **kwargs):
        calls.update(kwargs)
        return {}

    monkeypatch.setattr("lms_interface.cleanup.cleanup_missing_by_due_date", fake_cleanup)
    monkeypatch.setattr("lms_interface.cli.cleanup.connect", lambda args: object())
    assert cli.main(["cleanup", "missing", "--course-id", "1", "--plain-output"]) == 0
    assert calls["dry_run"] is True

    assert (
        cli.main(["cleanup", "missing", "--course-id", "1", "--plain-output",
                  "--apply", "--yes"])
        == 0
    )
    assert calls["dry_run"] is False


def test_deprecate_previews_then_writes_after_confirmation(monkeypatch):
    edit = Mock()
    assignment = SimpleNamespace(assignment=SimpleNamespace(name="HW1", edit=edit))
    course = Mock()
    course.get_assignment.return_value = assignment
    monkeypatch.setattr("lms_interface.cli.cleanup.connect", lambda args: course)

    cli.main(["cleanup", "deprecate", "--course-id", "1", "--assignment-id", "2"])
    edit.assert_not_called()

    monkeypatch.setattr("builtins.input", lambda _: "n")
    cli.main(["cleanup", "deprecate", "--course-id", "1", "--assignment-id", "2", "--apply"])
    edit.assert_not_called()

    monkeypatch.setattr("builtins.input", lambda _: "y")
    cli.main(["cleanup", "deprecate", "--course-id", "1", "--assignment-id", "2", "--apply"])
    edit.assert_called_once()
    assert edit.call_args.kwargs["assignment"]["name"] == "HW1 (deprecated)"


def test_cleanup_missing_lists_submissions_once_per_assignment():
    from lms_interface.cleanup import cleanup_missing_by_due_date

    submissions = [
        SimpleNamespace(
            user_id=uid,
            excused=False,
            late_policy_status="none",
            missing=False,
            workflow_state="unsubmitted",
            submitted_at=None,
            edit=Mock(),
        )
        for uid in (1, 2, 3)
    ]
    assignment = Mock(id=9, due_at="2026-01-01T00:00:00Z", published=True)
    assignment.name = "A"
    assignment.get_submissions.return_value = submissions
    course = Mock()
    course.get_students.return_value = [SimpleNamespace(user_id=u) for u in (1, 2, 3)]
    course.get_assignments.return_value = [assignment]

    stats = cleanup_missing_by_due_date(
        course, now=datetime(2026, 2, 1, tzinfo=timezone.utc)
    )
    assert assignment.get_submissions.call_count == 1
    assignment.get_submission.assert_not_called()
    assert stats["updated_to_missing"] == 3


def test_peer_review_push_previews_without_writing(monkeypatch, tmp_path):
    calls = []

    def fake_push(course, work_dir, *, push, include_comments):
        calls.append(push)
        return {"paper_grades_and_comments": 2, "participation_grades": 3, "written": 5 if push else 0}

    monkeypatch.setattr("lms_interface.peer_review.push_peer_review_workspace", fake_push)
    monkeypatch.setattr("lms_interface.cli.peer_review.connect", lambda args: object())
    base = ["peer-review", "push", "--course-id", "1", "--work-dir", str(tmp_path)]
    cli.main(base)
    assert calls == [False]
    cli.main(base + ["--prod", "--apply", "--yes"])
    assert calls == [False, False, True]


def test_peer_review_finalize_imports_forms_with_saved_credentials(monkeypatch, tmp_path):
    import json

    (tmp_path / "google-peer-review-forms.json").write_text(
        json.dumps(
            {
                "folder": {},
                "forms": [],
                "google_auth": {"client_secret": "/c.json", "token_path": "/t.json"},
            }
        )
    )
    imported = {}
    monkeypatch.setattr(
        "lms_interface.google_peer_review.import_forms",
        lambda work_dir, secret, token, port: imported.update(secret=secret, token=token) or 1,
    )
    monkeypatch.setattr(
        "lms_interface.peer_review.finalize_peer_review_workspace", lambda work_dir: {}
    )
    assert cli.main(["peer-review", "finalize", "--work-dir", str(tmp_path)]) == 0
    assert str(imported["secret"]) == "/c.json"
    assert str(imported["token"]) == "/t.json"

import csv
import io
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lms_interface.peer_evaluation import (
    MISSING_COMMENT,
    analyze,
    load_aliases,
    publish,
    sheet_target,
)

ROSTER = [
    {"id": "1", "name": "Alice Example"},
    {"id": "2", "name": "Bob Example"},
    {"id": "3", "name": "Casey Example"},
]
HEADERS = [
    "Timestamp",
    "Class",
    "What project is this for?",
    "What is your name?",
    "What is your teammate's name?",
    "How would you rate their performance?",
]


def evaluate(rows, **kwargs):
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(HEADERS)
    writer.writerows(rows)
    return analyze(
        buffer.getvalue(),
        ROSTER,
        kwargs.pop("aliases", {}),
        "CST334",
        kwargs.pop("project", None),
        datetime(2026, 12, 1, tzinfo=timezone.utc),
        datetime(2026, 12, 15, tzinfo=timezone.utc),
        timezone.utc,
        12,
        **kwargs,
    )


def response(
    name="Alice Example",
    peer="Bob Example",
    rating=3,
    date="12/10/2026 12:00:00",
    project="PA3",
):
    return [date, "CST334", project, name, peer, rating]


def test_missing_submission_halves_earned_score_and_no_reviews_skip():
    plan = evaluate([response(rating=2)])
    alice, bob, casey = plan["rows"]
    assert alice["submitted"] and alice["score"] is None
    assert bob["score"] == 4
    assert bob["comment"] == MISSING_COMMENT
    assert casey["note"] == "no peer reviews"
    assert casey["score"] is None


@pytest.mark.parametrize("rating,score", [(1, 0), (1.5, 3), (3, 6), (5, 6)])
def test_formula_boundaries(rating, score):
    assert evaluate([response(rating=rating)])["rows"][1]["score"] == score


def test_latest_resolved_response_replaces_all_earlier_ratings():
    plan = evaluate(
        [
            response(rating=1),
            response(
                name="A. Example",
                peer="Casey Example",
                rating=4,
                date="12/11/2026 12:00:00",
            ),
        ],
        aliases={"a. example": "1"},
    )
    assert plan["retained_responses"] == 1
    assert plan["rows"][1]["score"] is None
    assert plan["rows"][2]["score"] == 6


def test_independent_reviewers_both_count_and_self_rating_not_needed():
    plan = evaluate([response(rating=1), response(name="Casey Example", rating=3)])
    assert plan["rows"][1]["peer_reviews"] == 2
    assert plan["rows"][1]["score"] == 4


def test_unmatched_name_generates_unselected_candidates():
    plan = evaluate([response(name="Alic Example")])
    assert plan["suggestions"][0]["selected_id"] is None
    assert plan["suggestions"][0]["candidates"][0]["id"] == "1"


@pytest.mark.parametrize("rating", ["nan", "inf", "", 0, 6])
def test_invalid_ratings_block(rating):
    assert evaluate([response(rating=rating)])["errors"]


def test_filter_and_project_ambiguity():
    assert evaluate([response(project="PA3"), response(project="PA4")])["errors"]
    assert not evaluate(
        [response(project="PA3"), response(project="PA4")], project="PA3"
    )["errors"]
    assert evaluate([response(date="11/01/2026 12:00:00")])["errors"]
    assert evaluate([response(date="invalid")])["errors"]


def test_conflicting_tie_blocks():
    assert evaluate([response(rating=1), response(rating=4)])["errors"]


def test_alias_formats_and_reviewed_suggestions(tmp_path):
    path = tmp_path / "names.yaml"
    for text in (
        "Alice Example: [Al]\n",
        'students:\n  "1":\n    aliases: [Al]\n',
        "suggestions:\n- name: Al\n  selected_id: 1\n",
    ):
        path.write_text(text)
        assert load_aliases(path, ROSTER)["al"] == "1"
    path.write_text("suggestions:\n- name: Al\n  selected_id: null\n")
    assert load_aliases(path, ROSTER) == {}


def test_sheet_gid_parsing():
    assert sheet_target("https://docs.google.com/spreadsheets/d/abc/edit#gid=42") == (
        "abc",
        42,
    )
    with pytest.raises(ValueError):
        sheet_target("https://example.org/spreadsheets/d/abc/edit#gid=42")


def publishing_plan():
    plan = evaluate([response()])
    plan.update(
        assignment_id=99,
        course_id=10,
        api_url="https://canvas.example",
        maximum=12,
        start="start",
        end="end",
        timezone="UTC",
    )
    for row in plan["rows"]:
        row["previous_score"] = None
    return plan


def fake_course():
    submission = Mock(score=None, excused=False)
    assignment = Mock(points_possible=12)
    assignment.get_submission.return_value = submission
    course = Mock()
    course.get_assignment.return_value = SimpleNamespace(assignment=assignment)
    course.get_students.return_value = [SimpleNamespace(id=s["id"]) for s in ROSTER]
    return course, submission


def test_confirmed_publish_and_retry_do_not_duplicate(tmp_path):
    course, submission = fake_course()
    plan = publishing_plan()
    publish(plan, course, tmp_path, confirm=lambda _: "no")
    submission.edit.assert_not_called()
    publish(plan, course, tmp_path, confirm=lambda _: "PUSH")
    submission.edit.assert_called_once_with(
        submission={"posted_grade": 6}, comment={"text_comment": MISSING_COMMENT}
    )
    publish(plan, course, tmp_path, confirm=lambda _: "PUSH")
    assert submission.edit.call_count == 1


def test_changed_grade_and_unresolved_names_block(tmp_path):
    course, submission = fake_course()
    plan = publishing_plan()
    submission.score = 8
    with pytest.raises(ValueError, match="score changed"):
        publish(plan, course, tmp_path)
    plan["suggestions"] = ["unresolved"]
    with pytest.raises(ValueError, match="Resolve"):
        publish(plan, course, tmp_path)
    submission.edit.assert_not_called()


def test_uncertain_write_stops_retry(tmp_path):
    course, submission = fake_course()
    submission.edit.side_effect = RuntimeError("connection lost")
    plan = publishing_plan()
    with pytest.raises(RuntimeError):
        publish(plan, course, tmp_path, confirm=lambda _: "PUSH")
    with pytest.raises(ValueError, match="Uncertain"):
        publish(plan, course, tmp_path, confirm=lambda _: "PUSH")
    assert submission.edit.call_count == 1


def test_repeated_form_headers_preserve_each_teammate():
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(HEADERS + HEADERS[-2:])
    writer.writerow(response() + ["Casey Example", 2])
    plan = analyze(
        buffer.getvalue(),
        ROSTER,
        {},
        "CST334",
        None,
        datetime(2026, 12, 1, tzinfo=timezone.utc),
        datetime(2026, 12, 15, tzinfo=timezone.utc),
        timezone.utc,
        12,
    )
    assert not plan["errors"]
    assert plan["rows"][1]["score"] == 6
    assert plan["rows"][2]["score"] == 4


def test_csv_preview_and_saved_publish_use_same_snapshot(tmp_path, monkeypatch):
    import json

    from lms_interface import canvas_interface
    from lms_interface.peer_evaluation import main

    course, submission = fake_course()
    course.get_students.return_value = [SimpleNamespace(**s) for s in ROSTER]
    interface = Mock(canvas_url="https://canvas.example")
    interface.get_course.return_value = course
    monkeypatch.setattr(
        canvas_interface, "CanvasInterface", Mock(return_value=interface)
    )
    source = tmp_path / "source.csv"
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(HEADERS)
    writer.writerow(response())
    source.write_text(buffer.getvalue())
    work = tmp_path / "work"
    destination = [
        "--course-id",
        "10",
        "--assignment-id",
        "99",
        "--work-dir",
        str(work),
    ]
    main(
        destination
        + [
            "--input-csv",
            str(source),
            "--class-name",
            "CST334",
            "--start-date",
            "2026-12-01",
            "--end-date",
            "2026-12-15",
            "--google-client-secret",
            str(tmp_path / "client.json"),
            "--google-token-path",
            str(tmp_path / "custom-token.json"),
        ]
    )
    plan = json.loads((work / "plan.json").read_text())
    assert plan["rows"][1]["score"] == 6
    assert (work / "responses.csv").read_text() == source.read_text()
    submission.edit.assert_not_called()
    # A subsequent preview remembers both credential paths without extra flags.
    main(
        destination
        + [
            "--input-csv",
            str(source),
            "--class-name",
            "CST334",
            "--start-date",
            "2026-12-01",
            "--end-date",
            "2026-12-15",
        ]
    )
    saved = json.loads((work / "plan.json").read_text())
    assert saved["google_auth"]["client_secret"] == str(tmp_path / "client.json")
    assert saved["google_auth"]["token_path"] == str(tmp_path / "custom-token.json")
    # Publishing needs no access to the original CSV or Google services.
    source.unlink()
    monkeypatch.setattr("builtins.input", lambda _: "cancel")
    # publish's input is injected explicitly in unit tests; CLI resolves it at call time.
    main(destination + ["--push"])
    submission.edit.assert_not_called()
    monkeypatch.setattr("builtins.input", lambda _: "PUSH")
    main(destination + ["--push"])
    submission.edit.assert_called_once()


def test_sheet_download_uses_gid_and_timezone(tmp_path, monkeypatch):
    from lms_interface.peer_evaluation import download_sheet

    creds = Mock(valid=True, expired=False)
    creds.to_json.return_value = "{}"
    monkeypatch.setattr(
        "google.oauth2.credentials.Credentials.from_authorized_user_file",
        Mock(return_value=creds),
    )
    token = tmp_path / "token.json"
    token.write_text("{}")
    service = Mock()
    service.get.return_value.execute.return_value = {
        "properties": {"timeZone": "America/Los_Angeles"},
        "sheets": [
            {"properties": {"sheetId": 0, "title": "Other"}},
            {"properties": {"sheetId": 42, "title": "Form Responses"}},
        ],
    }
    service.values.return_value.get.return_value.execute.return_value = {
        "values": [HEADERS, response()]
    }
    build = Mock()
    build.return_value.spreadsheets.return_value = service
    monkeypatch.setattr("googleapiclient.discovery.build", build)
    text, tz = download_sheet(
        "https://docs.google.com/spreadsheets/d/abc/edit#gid=42", None, token
    )
    assert tz == "America/Los_Angeles"
    assert "Alice Example" in text
    service.values.return_value.get.assert_called_once_with(
        spreadsheetId="abc",
        range="'Form Responses'",
        valueRenderOption="FORMATTED_VALUE",
    )


def test_preview_table_keeps_values_literal_and_comment_once():
    from rich.console import Console

    from lms_interface.peer_evaluation import preview

    plan = publishing_plan()
    plan["rows"][0]["name"] = "Alice [Example]"
    output = io.StringIO()
    preview(plan, console=Console(file=output, width=150, color_system=None))
    rendered = output.getvalue()
    assert "│" in rendered
    assert "Alice [Example]" in rendered
    assert "6.00 / 12.00" in rendered
    assert "Reviews" in rendered
    assert "Submitted" in rendered
    assert "No peer reviews; no grade update" in rendered
    assert "Half credit; email-ASAP comment" in rendered
    assert rendered.count(MISSING_COMMENT) == 1


def test_editable_names_round_trip_unknown_and_preserve_aliases(tmp_path):
    import yaml

    from lms_interface.peer_evaluation import editable_names

    plan = evaluate([response(name="Al", peer="Bob Example")])
    names = editable_names(ROSTER, plan)
    assert list(names)[-1] == "UNKNOWN"
    assert names["UNKNOWN"] == {"Al": 1}
    assert names["Alice Example"] == {}
    names["Alice Example"]["Al"] = names["UNKNOWN"].pop("Al")
    names["Alice Example"]["Alice E."] = 0
    source = tmp_path / "names.yaml"
    source.write_text(yaml.safe_dump(names, sort_keys=False))
    aliases = load_aliases(source, ROSTER)
    resolved = evaluate([response(name="Al")], aliases=aliases)
    assert not resolved["suggestions"]
    updated = editable_names(ROSTER, resolved, source)
    assert updated["Alice Example"]["Al"] == 1
    assert "Alice E." in updated["Alice Example"]
    assert updated["Bob Example"] == {"Bob Example": 1}
    assert updated["UNKNOWN"] == {}


def test_editable_names_duplicate_roster_names_use_explicit_ids(tmp_path):
    import yaml

    from lms_interface.peer_evaluation import editable_names

    roster = [{"id": "1", "name": "Alex Example"}, {"id": "2", "name": "Alex Example"}]
    names = editable_names(roster, {"observed_names": {}, "suggestions": []})
    names["Alex Example [Canvas ID: 2]"]["Alex E."] = 1
    source = tmp_path / "names.yaml"
    source.write_text(yaml.safe_dump(names, sort_keys=False))
    assert load_aliases(source, roster) == {"alex e.": "2"}


def test_multiple_names_require_approval_and_round_trip(tmp_path):
    import yaml

    from lms_interface.peer_evaluation import editable_names, load_groups

    entry = "Bob Example, Casey Example"
    plan = evaluate([response(peer=entry)])
    assert plan["errors"]
    assert not plan["suggestions"]
    assert all(row["score"] is None for row in plan["rows"])
    assert plan["rows"][0]["submitted"]
    names = editable_names(ROSTER, plan)
    assert list(names)[-1] == "UNKNOWN"
    assert names["MULTIPLE_NAMES"][entry] == {
        "approved": False,
        "students": ["Bob Example", "Casey Example"],
    }
    names["MULTIPLE_NAMES"][entry]["approved"] = True
    source = tmp_path / "names.yaml"
    source.write_text(yaml.safe_dump(names, sort_keys=False))
    resolved = evaluate(
        [response(peer=entry)],
        aliases=load_aliases(source, ROSTER),
        groups=load_groups(source),
    )
    assert not resolved["errors"]
    assert [r["peer_reviews"] for r in resolved["rows"]] == [0, 1, 1]
    assert [r["score"] for r in resolved["rows"]] == [None, 6, 6]
    regenerated = editable_names(ROSTER, resolved, source)
    assert regenerated["MULTIPLE_NAMES"][entry]["approved"] is True


@pytest.mark.parametrize("delimiter", [", ", " and ", " AND "])
def test_multiple_names_delimiters_and_ignore(delimiter):
    entry = delimiter.join(["Bob Example", "Casey Example"])
    plan = evaluate(
        [response(peer=entry)],
        groups={
            entry.casefold(): {"approved": True, "action": "ignore", "students": []}
        },
    )
    assert not plan["errors"]
    assert plan["rows"][0]["submitted"]
    assert all(row["peer_reviews"] == 0 for row in plan["rows"])
    pending = evaluate([response(peer=entry)])
    assert pending["multiple_names"][entry]["students"] == [
        "Bob Example",
        "Casey Example",
    ]


@pytest.mark.parametrize(
    "students",
    [
        ["Bob Example", "Bob Example"],
        ["Bob Example"],
        ["Bob Example", "Unknown Person"],
        ["Alice Example", "Bob Example"],
    ],
)
def test_invalid_or_self_group_targets_block(students):
    entry = "Bob Example and Casey Example"
    plan = evaluate(
        [response(peer=entry)],
        groups={entry.casefold(): {"approved": True, "students": students}},
    )
    assert plan["errors"]
    assert all(row["peer_reviews"] == 0 for row in plan["rows"])


def test_group_and_individual_overlap_blocks_without_double_counting():
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(HEADERS + HEADERS[-2:])
    entry = "Bob Example, Casey Example"
    writer.writerow(response() + [entry, 3])
    plan = analyze(
        buffer.getvalue(),
        ROSTER,
        {},
        "CST334",
        None,
        datetime(2026, 12, 1, tzinfo=timezone.utc),
        datetime(2026, 12, 15, tzinfo=timezone.utc),
        timezone.utc,
        12,
        groups={
            entry.casefold(): {
                "approved": True,
                "students": ["Bob Example", "Casey Example"],
            }
        },
    )
    assert plan["errors"]
    assert plan["rows"][1]["peer_reviews"] == 1


def test_composite_alias_cannot_silently_assign_group_to_one_student():
    entry = "Bob Example, Casey Example"
    plan = evaluate([response(peer=entry)], aliases={entry.casefold(): "2"})
    assert plan["errors"]
    assert all(row["peer_reviews"] == 0 for row in plan["rows"])

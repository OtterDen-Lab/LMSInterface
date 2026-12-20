"""Roster-based peer evaluation grading with local review before publishing."""

from __future__ import annotations

import argparse
import csv
import difflib
import hashlib
import io
import json
import math
import re
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text

DEFAULT_SHEET = "https://docs.google.com/spreadsheets/d/1lHFCd9VKClL-3mrcDhBoYZdsx0tyINQvxfWfa8iH-94/edit?gid=1463460555#gid=1463460555"
MISSING_COMMENT = (
    "You are receiving half credit because you have not submitted your peer "
    "evaluation. Please email me ASAP."
)


def key(value):
    return " ".join(str(value).split()).casefold()


def save_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


def sheet_target(url):
    parsed = urlparse(url)
    match = re.fullmatch(r"/spreadsheets/d/([\w-]+)(?:/.*)?", parsed.path)
    if parsed.hostname != "docs.google.com" or not match:
        raise ValueError("Expected a Google Sheets spreadsheet URL")
    params = {**parse_qs(parsed.query), **parse_qs(parsed.fragment)}
    if "gid" not in params:
        raise ValueError("Sheet URL must include a worksheet gid")
    return match[1], int(params["gid"][0])


def download_sheet(url, client_secret, token_path, port=8765):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    sheet_id, gid = sheet_target(url)
    scopes = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
    creds = (
        Credentials.from_authorized_user_file(str(token_path), scopes)
        if token_path.exists()
        else None
    )
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    if not creds or not creds.valid:
        if client_secret is None:
            raise ValueError(
                "--google-client-secret is required for first Sheets login"
            )
        creds = InstalledAppFlow.from_client_secrets_file(
            str(client_secret), scopes
        ).run_local_server(port=port, open_browser=False)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(creds.to_json())
    token_path.chmod(0o600)
    service = build("sheets", "v4", credentials=creds).spreadsheets()
    metadata = service.get(spreadsheetId=sheet_id).execute()
    sheets = [s for s in metadata["sheets"] if s["properties"]["sheetId"] == gid]
    if len(sheets) != 1:
        raise ValueError(f"Worksheet gid={gid} not found")
    title = sheets[0]["properties"]["title"].replace("'", "''")
    values = (
        service.values()
        .get(
            spreadsheetId=sheet_id,
            range=f"'{title}'",
            valueRenderOption="FORMATTED_VALUE",
        )
        .execute()
        .get("values", [])
    )
    buffer = io.StringIO()
    csv.writer(buffer).writerows(values)
    return buffer.getvalue(), metadata.get("properties", {}).get("timeZone", "UTC")


def timestamp(value, tz):
    value = value.strip()
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        result = None
        for fmt in ("%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y %I:%M:%S %p"):
            try:
                result = datetime.strptime(value, fmt)
                break
            except ValueError:
                pass
        if result is None:
            raise ValueError(f"Unrecognized timestamp: {value!r}")
    return result.replace(tzinfo=tz) if result.tzinfo is None else result


def column(headers, choices, required=True):
    for choice in choices:
        if choice in headers:
            return choice
    if required:
        raise ValueError(f"Missing column: {' or '.join(choices)}")
    return None


def load_aliases(path, roster):
    aliases = {}
    if path is None:
        return aliases
    data = yaml.safe_load(path.read_text()) or {}
    by_name = defaultdict(list)
    for student in roster:
        by_name[key(student["name"])].append(student["id"])
    entries = []
    if "students" in data:
        for user_id, details in data["students"].items():
            entries.extend((name, str(user_id)) for name in details.get("aliases", []))
    elif "suggestions" not in data:
        for name, alternatives in data.items():
            if name in {"UNKNOWN", "MULTIPLE_NAMES"}:
                continue
            explicit = re.fullmatch(r"(.*) \[Canvas ID: (\d+)\]", name)
            if explicit:
                entries.extend((alias, explicit[2]) for alias in alternatives or {})
                continue
            ids = by_name[key(name)]
            if len(ids) != 1:
                raise ValueError(f"Alias target {name!r} is not a unique roster name")
            entries.extend((alias, ids[0]) for alias in [name, *(alternatives or {})])
    for suggestion in data.get("suggestions", []):
        if suggestion.get("selected_id") is not None:
            entries.append((suggestion["name"], str(suggestion["selected_id"])))
    valid_ids = {s["id"] for s in roster}
    for name, user_id in entries:
        if user_id not in valid_ids:
            raise ValueError(f"Alias {name!r} targets a student outside this roster")
        if key(name) in aliases and aliases[key(name)] != user_id:
            raise ValueError(f"Conflicting alias: {name!r}")
        aliases[key(name)] = user_id
    return aliases


def load_groups(path):
    data = (yaml.safe_load(path.read_text()) or {}) if path else {}
    groups = data.get("MULTIPLE_NAMES", {})
    if not isinstance(groups, dict):
        raise ValueError("MULTIPLE_NAMES must be a dictionary")
    normalized = {}
    for name, details in groups.items():
        if not isinstance(details, dict):
            raise ValueError(f"Invalid MULTIPLE_NAMES entry: {name}")
        if key(name) in normalized:
            raise ValueError(f"Duplicate MULTIPLE_NAMES entry: {name}")
        if not isinstance(details.get("approved", False), bool):
            raise ValueError(f"approved must be true or false for {name}")
        if details.get("action", "split") not in {"split", "ignore"}:
            raise ValueError(f"Unknown group action for {name}")
        students = details.get("students", [])
        if not isinstance(students, list) or not all(
            isinstance(s, str) for s in students
        ):
            raise ValueError(f"students must be a list of roster names for {name}")
        normalized[key(name)] = details
    return normalized


def editable_names(roster, plan, source=None):
    """Group spellings under roster names, with unresolved spellings last."""
    counts = defaultdict(int)
    for student in roster:
        counts[student["name"]] += 1
    result = {}
    labels = {}
    for student in sorted(roster, key=lambda s: (key(s["name"]), s["id"])):
        label = student["name"]
        if counts[label] > 1 or label in {"UNKNOWN", "MULTIPLE_NAMES"}:
            label += f" [Canvas ID: {student['id']}]"
        labels[student["id"]] = label
        result[label] = {}
    # Preserve approved spellings even when absent from the current responses.
    previous = (yaml.safe_load(source.read_text()) or {}) if source else {}
    for label, names in previous.items():
        if label in result and isinstance(names, (dict, list)):
            result[label].update({name: 0 for name in names})
    for user_id, names in plan["observed_names"].items():
        result[labels[user_id]].update(names)
    groups = dict(previous.get("MULTIPLE_NAMES", {}))
    groups.update(plan.get("multiple_names", {}))
    if groups:
        result["MULTIPLE_NAMES"] = groups
    result["UNKNOWN"] = {
        s["name"]: len(s["rows"])
        for s in sorted(plan["suggestions"], key=lambda s: key(s["name"]))
    }
    return result


def analyze(
    text,
    roster,
    aliases,
    class_name,
    project_name,
    start,
    end,
    tz,
    maximum,
    groups=None,
):
    groups = groups or {}
    reader = csv.DictReader(io.StringIO(text))
    # Forms repeats each teammate question verbatim. Match pandas' historical
    # positional suffixes without losing those columns in DictReader.
    counts = defaultdict(int)
    headers = []
    for header in reader.fieldnames or []:
        count = counts[header]
        counts[header] += 1
        headers.append(f"{header}.{count}" if count else header)
    if len(headers) != len(set(headers)):
        raise ValueError("Ambiguous repeated CSV headers")
    reader.fieldnames = headers
    time_col = column(headers, ["Timestamp"])
    class_col = column(headers, ["What class is this for?", "Class"])
    project_col = column(
        headers, ["Programming Assignment Number", "What project is this for?"], False
    )
    name_col = column(headers, ["What is your name?", "First and Last Name"])
    # Self-rating is deliberately excluded from the grade.
    peer_cols = [h for h in headers if h.startswith("What is your teammate's name")]
    if not peer_cols:
        raise ValueError("No supported teammate columns found")
    errors, selected, available = [], [], defaultdict(int)
    for number, row in enumerate(reader, 2):
        if not any(row.values()):
            continue
        label = row.get(class_col) or ""
        project = (
            (row.get(project_col) or "general").strip() if project_col else "general"
        )
        available[f"{label} :: {project}"] += 1
        if key(label) != key(class_name):
            continue
        if project_name and key(project) != key(project_name):
            continue
        try:
            when = timestamp(row.get(time_col) or "", tz)
        except ValueError as exc:
            errors.append(f"Row {number}: {exc}")
            continue
        if start <= when <= end:
            selected.append((number, when, project, row))
    projects = {key(item[2]) for item in selected}
    if len(projects) > 1:
        errors.append("Multiple projects in window; specify --project-name")
    if not selected:
        errors.append("No responses matched the class, project, and time window")
    lookup = defaultdict(list)
    for student in roster:
        lookup[key(student["name"])].append(student["id"])
    unresolved = {}
    observed = defaultdict(lambda: defaultdict(int))
    multiple = {}
    labels = {f"{s['name']} [Canvas ID: {s['id']}]": s["id"] for s in roster}

    def group_targets(name, number):
        parts = [
            p.strip() for p in re.split(r",|\s+and\s+", name, flags=re.I) if p.strip()
        ]
        details = groups.get(key(name))
        if details is None:
            if len(parts) < 2 or len(lookup[key(name)]) == 1:
                return None
            proposed = []
            for part in parts:
                candidates = sorted(
                    roster,
                    key=lambda s: difflib.SequenceMatcher(
                        None, key(part), key(s["name"])
                    ).ratio(),
                    reverse=True,
                )
                candidate = candidates[0]
                label = candidate["name"]
                if len(lookup[key(label)]) != 1:
                    label += f" [Canvas ID: {candidate['id']}]"
                proposed.append(label)
            details = {"approved": False, "students": proposed}
        multiple[name] = details
        if not details.get("approved", False):
            errors.append(f"Row {number}: review MULTIPLE_NAMES entry for {name}")
            return []
        if details.get("action") == "ignore":
            return []
        targets = []
        for student in details.get("students", []):
            ids = lookup[key(student)]
            target = labels.get(student) or (ids[0] if len(ids) == 1 else None)
            if target is None:
                errors.append(
                    f"Row {number}: group target is not a unique roster name: {student}"
                )
                return []
            targets.append(target)
        if len(targets) < 2 or len(set(targets)) != len(targets):
            errors.append(
                f"Row {number}: group must contain at least two distinct roster students"
            )
            return []
        return targets

    def resolve(name, number):
        name = (name or "").strip()
        if key(name) in aliases:
            user_id = aliases[key(name)]
            observed[user_id][name] += 1
            return user_id
        ids = lookup[key(name)]
        if len(ids) == 1:
            observed[ids[0]][name] += 1
            return ids[0]
        if name not in unresolved:
            candidates = sorted(
                roster,
                key=lambda s: difflib.SequenceMatcher(
                    None, key(name), key(s["name"])
                ).ratio(),
                reverse=True,
            )[:3]
            unresolved[name] = {
                "name": name,
                "selected_id": None,
                "rows": [],
                "candidates": [
                    {
                        **s,
                        "similarity": round(
                            difflib.SequenceMatcher(
                                None, key(name), key(s["name"])
                            ).ratio(),
                            3,
                        ),
                    }
                    for s in candidates
                ],
            }
        unresolved[name]["rows"].append(number)
        return None

    latest = {}
    for number, when, project, row in selected:
        user_id = resolve(row.get(name_col), number)
        if user_id is None:
            continue
        dedup = (user_id, key(project))
        previous = latest.get(dedup)
        if previous and previous[1] == when and previous[3] != row:
            errors.append(f"Rows {previous[0]} and {number}: conflicting timestamp tie")
        if previous is None or when > previous[1]:
            latest[dedup] = (number, when, project, row)
    ratings = defaultdict(list)
    teammate_comments = defaultdict(list)
    submitted = {user_id for user_id, _ in latest}
    for (reviewer, _), (number, _, _, row) in latest.items():
        seen = set()
        for name_header in peer_cols:
            name = (row.get(name_header) or "").strip()
            if key(name) in {"", "none", "n/a", "na"} or key(name).startswith("no "):
                continue
            targets = group_targets(name, number)
            if targets is None:
                user_id = resolve(name, number)
                targets = [user_id] if user_id is not None else []
            if not targets:
                continue
            if reviewer in targets or any(user_id in seen for user_id in targets):
                errors.append(
                    f"Row {number}: self or duplicate teammate rating for {name}"
                )
                continue
            seen.update(targets)
            suffix = name_header[len("What is your teammate's name") :]
            try:
                rating = float(
                    row.get(f"How would you rate their performance{suffix}", "")
                )
                if not math.isfinite(rating) or not 1 <= rating <= 5:
                    raise ValueError()
            except (TypeError, ValueError):
                errors.append(f"Row {number}: invalid rating for {name} (expected 1–5)")
                continue
            for user_id in targets:
                ratings[user_id].append(rating)
                comment_suffix = suffix[1:] if suffix.startswith("?") else suffix
                comment = (
                    row.get(f"Any specific comments?{comment_suffix}")
                    or row.get(f"Any specific comments?{suffix}")
                    or ""
                ).strip()
                if comment:
                    teammate_comments[user_id].append(comment)
    rows = []
    for student in roster:
        received = ratings[student["id"]]
        avg = sum(received) / len(received) if received else None
        score = (
            None
            if avg is None
            else (0 if avg <= 1 else maximum if avg >= 3 else avg / 3 * maximum)
        )
        has_self = student["id"] in submitted
        if score is not None and not has_self:
            score /= 2
        rows.append(
            {
                **student,
                "peer_average": avg,
                "peer_reviews": len(received),
                "teammate_comments": teammate_comments[student["id"]],
                "submitted": has_self,
                "score": score,
                "comment": (
                    MISSING_COMMENT if score is not None and not has_self else ""
                ),
                "note": "no peer reviews" if not received else "",
            }
        )
    return {
        "rows": rows,
        "errors": errors,
        "suggestions": list(unresolved.values()),
        "available_groups": dict(available),
        "selected_responses": len(selected),
        "retained_responses": len(latest),
        "observed_names": {user_id: dict(names) for user_id, names in observed.items()},
        "multiple_names": multiple,
    }


def preview(plan, console=None):
    console = console or Console()

    def emit(message):
        console.print(message, markup=False, highlight=False)

    def points(value):
        return "—" if value is None else f"{value:.2f}"

    emit(
        f"Canvas {plan['api_url']} course {plan['course_id']} assignment {plan['assignment_id']}"
    )
    emit(f"Window: {plan['start']} through {plan['end']} ({plan['timezone']})")
    if "class_name" in plan:
        emit(
            f"Class: {plan['class_name']}; project: {plan['project_name'] or 'selected group'}"
        )
    emit(
        f"Responses: {plan['selected_responses']} selected, {plan['retained_responses']} retained"
    )
    table = Table(box=box.ROUNDED, header_style="bold", show_lines=True)
    table.add_column("Student", ratio=2)
    table.add_column("Grade", justify="right")
    table.add_column("Current", justify="right")
    table.add_column("Reviews", justify="right")
    table.add_column("Peer avg", justify="right")
    table.add_column("Submitted", justify="center")
    table.add_column("Notes", ratio=2)
    table.add_column("Teammate comments", width=40, max_width=40, overflow="fold")
    for row in plan["rows"]:
        notes = []
        if row["score"] is None:
            notes.append("No peer reviews; no grade update")
        elif not row["submitted"]:
            notes.append("Half credit; email-ASAP comment")
        if row.get("note") and row["score"] is not None:
            notes.append(row["note"])
        grade = (
            "—"
            if row["score"] is None
            else f"{points(row['score'])} / {points(plan['maximum'])}"
        )
        cells = [
            row["name"],
            grade,
            points(row.get("previous_score")),
            str(row["peer_reviews"]),
            points(row.get("peer_average")),
            "Yes" if row["submitted"] else "No",
            "; ".join(notes),
            "\n".join(
                f"• {' '.join(comment.split())}"
                for comment in row.get("teammate_comments", [])
            )
            or "—",
        ]
        peer_average = row.get("peer_average")
        style = "yellow" if notes else None
        if peer_average is not None and peer_average < 3:
            style = "bold red"
        table.add_row(*(Text(cell) for cell in cells), style=style)
    console.print(table)
    comments = list(
        dict.fromkeys(row["comment"] for row in plan["rows"] if row["comment"])
    )
    for comment in comments:
        emit(f"Missing-evaluation comment: {comment}")
    for name, details in plan.get("multiple_names", {}).items():
        action = "ignored" if details.get("action") == "ignore" else "split"
        status = action if details.get("approved") else "needs approval"
        emit(f"MULTIPLE_NAMES ({status}): {name}")
        if action == "split":
            emit("  Students: " + "; ".join(details["students"]))
    for error in plan["errors"]:
        emit(f"BLOCKED: {error}")
    if plan["suggestions"]:
        emit(
            "BLOCKED: move names from UNKNOWN under the correct student in names.yaml, then rerun with --names-file"
        )
        for suggestion in sorted(plan["suggestions"], key=lambda s: key(s["name"])):
            emit(f"  Unresolved: {suggestion['name']}")
    if plan["errors"]:
        emit("Available class/project groups:")
        for group, count in plan["available_groups"].items():
            emit(f"  {group}: {count} responses")


def publish_state_path(plan, work_dir):
    destination = json.dumps(
        [plan["api_url"], plan["course_id"], plan["assignment_id"]]
    )
    digest = hashlib.sha256(destination.encode()).hexdigest()[:16]
    return work_dir / f"publish-state-{digest}.json"


def retarget_plan(saved, args, course, api_url):
    """Recalculate a saved snapshot against a different Canvas destination."""
    destination = {
        "api_url": api_url,
        "course_id": args.course_id,
        "assignment_id": args.assignment_id,
    }
    state_path = publish_state_path(destination, args.work_dir)
    archived = state_path.with_name(state_path.name.replace("publish-state-", "plan-"))
    if state_path.exists():
        if not archived.exists():
            raise ValueError(
                "Requested destination has publishing history without a saved preview; use a new workspace with the same --names-file"
            )
        plan = json.loads(archived.read_text())
        if plan["source_sha256"] != saved["source_sha256"]:
            raise ValueError(
                "Requested destination has history for different responses; use a new workspace with the same --names-file"
            )
        save_preview(plan, args.work_dir)
        print("Resuming the existing saved preview for this Canvas destination.")
        return plan
    assignment = course.get_assignment(args.assignment_id)
    if assignment is None:
        raise ValueError("Assignment not found in the requested destination")
    maximum = float(assignment.assignment.points_possible or 0)
    if not math.isfinite(maximum) or maximum <= 0:
        raise ValueError("Assignment must have positive finite points_possible")
    roster = [
        {"id": str(s.id), "name": s.name}
        for s in course.get_students(include_names=True)
    ]
    if not roster:
        raise ValueError("Canvas roster is empty")
    snapshot_bytes = (args.work_dir / "responses.csv").read_bytes()
    if hashlib.sha256(snapshot_bytes).hexdigest() != saved["source_sha256"]:
        raise ValueError("Saved response snapshot changed; create a fresh preview")
    snapshot = snapshot_bytes.decode("utf-8")
    names_file = args.names_file or args.work_dir / "names.yaml"
    plan = analyze(
        snapshot,
        roster,
        load_aliases(names_file, roster),
        saved["class_name"],
        saved["project_name"],
        datetime.fromisoformat(saved["start"]),
        datetime.fromisoformat(saved["end"]),
        ZoneInfo(saved["timezone"]),
        maximum,
        groups=load_groups(names_file),
    )
    for row in plan["rows"]:
        row["previous_score"] = assignment.assignment.get_submission(
            int(row["id"])
        ).score
    result = {
        **saved,
        **plan,
        "course_id": args.course_id,
        "assignment_id": args.assignment_id,
        "api_url": api_url,
        "maximum": maximum,
        "aliases": load_aliases(names_file, roster),
    }
    names = editable_names(roster, result, names_file)
    (args.work_dir / "names.yaml").write_text(
        yaml.safe_dump(names, sort_keys=False, allow_unicode=True)
    )
    save_preview(result, args.work_dir)
    print(
        "Rebuilt preview for the requested Canvas destination using saved responses and name mappings."
    )
    return result


def save_preview(plan, work_dir):
    state_path = publish_state_path(plan, work_dir)
    archive = state_path.with_name(state_path.name.replace("publish-state-", "plan-"))
    save_json(archive, plan)
    save_json(work_dir / "plan.json", plan)
    with (work_dir / "scores.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(plan["rows"][0]))
        writer.writeheader()
        writer.writerows(
            {**row, "teammate_comments": "\n".join(row.get("teammate_comments", []))}
            for row in plan["rows"]
        )


def publish(plan, course, work_dir, confirm=None):
    if confirm is None:
        confirm = input
    if plan["errors"] or plan["suggestions"]:
        preview(plan)
        raise ValueError(
            "Resolve the blockers shown above, then rerun without --push to rebuild "
            "the preview using --names-file. Review the new preview before --push. "
            "Publishing uses the saved plan; it does not re-read name mappings."
        )
    assignment = course.get_assignment(plan["assignment_id"]).assignment
    if assignment.points_possible != plan["maximum"]:
        raise ValueError("Assignment maximum changed; create a fresh preview")
    current_ids = {str(s.id) for s in course.get_students(include_names=True)}
    if current_ids != {r["id"] for r in plan["rows"]}:
        raise ValueError("Roster changed; create a fresh preview")
    state_path = publish_state_path(plan, work_dir)
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    submissions = {}
    for row in plan["rows"]:
        user_id = row["id"]
        if row["score"] is None or state.get(user_id) == "done":
            continue
        submission = assignment.get_submission(
            int(user_id), include=["submission_comments"]
        )
        if state.get(user_id) == "pending":
            raise ValueError(
                f"Uncertain previous write for {user_id}; reconcile Canvas before retrying"
            )
        if getattr(submission, "excused", False):
            raise ValueError(f"Student {user_id} is excused; review before publishing")
        if submission.score != row["previous_score"]:
            raise ValueError(
                f"Canvas score changed for {user_id}; create a fresh preview"
            )
        submissions[user_id] = submission
    preview(plan)
    if not submissions:
        print("No remaining grades to publish")
        return
    if confirm(
        "Replace the displayed Canvas grades and add comments? [y/N]: "
    ).strip().casefold() not in {"y", "yes", "push"}:
        print("Cancelled")
        return
    for row in plan["rows"]:
        user_id = row["id"]
        if user_id not in submissions:
            continue
        state[user_id] = "pending"
        save_json(state_path, state)
        payload = {"submission": {"posted_grade": row["score"]}}
        if row["comment"]:
            payload["comment"] = {"text_comment": row["comment"]}
        submissions[user_id].edit(**payload)
        state[user_id] = "done"
        save_json(state_path, state)
    print("Publishing complete")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--course-id", required=True, type=int)
    parser.add_argument("--assignment-id", required=True, type=int)
    parser.add_argument("--work-dir", required=True, type=Path)
    parser.add_argument("--class-name")
    parser.add_argument("--project-name")
    parser.add_argument("--names-file", type=Path)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--sheet-url", default=DEFAULT_SHEET)
    source.add_argument("--input-csv", type=Path)
    parser.add_argument("--weeks-back", type=float)
    parser.add_argument("--start-date")
    parser.add_argument("--end-date")
    parser.add_argument(
        "--timezone", help="IANA timezone; CSV default: America/Los_Angeles"
    )
    parser.add_argument("--google-client-secret", type=Path)
    parser.add_argument(
        "--google-token-path",
        type=Path,
        help="Saved login token (remembered in this workspace)",
    )
    parser.add_argument("--google-oauth-port", type=int, default=8765)
    parser.add_argument("--prod", action="store_true")
    parser.add_argument(
        "--push",
        action="store_true",
        help="Publish the existing saved preview after confirmation",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        run(args)
    except (ValueError, OSError, ZoneInfoNotFoundError) as exc:
        parser.error(str(exc))


def run(args):
    from lms_interface.canvas_interface import CanvasInterface

    if args.push and args.dry_run:
        raise ValueError("--push and --dry-run cannot be combined")
    interface = CanvasInterface(prod=args.prod, privacy_mode="none")
    course = interface.get_course(args.course_id)
    plan_path = args.work_dir / "plan.json"
    # Only paths are persisted, never OAuth secrets or access tokens.
    saved = json.loads(plan_path.read_text()) if plan_path.exists() else {}
    auth = saved.get("google_auth", {})
    if args.google_client_secret is None and auth.get("client_secret"):
        args.google_client_secret = Path(auth["client_secret"])
    if args.google_token_path is None:
        args.google_token_path = (
            Path(auth["token_path"])
            if auth.get("token_path")
            else Path.home() / ".tokens/lms-peer-eval-sheets.json"
        )
    api_url = interface.canvas_url
    legacy_state = args.work_dir / "publish-state.json"
    if legacy_state.exists() and saved:
        target_state = publish_state_path(saved, args.work_dir)
        if target_state.exists():
            raise ValueError(
                "Both legacy and destination-specific publishing journals exist; reconcile them before continuing"
            )
        archive = target_state.with_name(
            target_state.name.replace("publish-state-", "plan-")
        )
        save_json(archive, saved)
        legacy_state.rename(target_state)
    if args.names_file is None and (args.work_dir / "names.yaml").exists():
        args.names_file = args.work_dir / "names.yaml"
    if args.push:
        plan = json.loads(plan_path.read_text())
        if (plan["course_id"], plan["assignment_id"], plan["api_url"]) != (
            args.course_id,
            args.assignment_id,
            api_url,
        ):
            plan = retarget_plan(plan, args, course, api_url)
        publish(plan, course, args.work_dir)
        return
    if not args.class_name:
        raise ValueError("--class-name is required when creating a preview")
    if (args.start_date is None) != (args.end_date is None):
        raise ValueError("Provide both --start-date and --end-date")
    if args.weeks_back is not None and args.start_date:
        raise ValueError("Explicit dates and --weeks-back are mutually exclusive")
    weeks = args.weeks_back if args.weeks_back is not None else 3
    if not math.isfinite(weeks) or weeks <= 0:
        raise ValueError("--weeks-back must be positive and finite")
    destination = {
        "api_url": api_url,
        "course_id": args.course_id,
        "assignment_id": args.assignment_id,
    }
    if publish_state_path(destination, args.work_dir).exists():
        raise ValueError(
            "This workspace has publishing history; use a new --work-dir for a fresh preview"
        )
    assignment = course.get_assignment(args.assignment_id)
    if assignment is None:
        raise ValueError("Assignment not found")
    maximum = float(assignment.assignment.points_possible or 0)
    if not math.isfinite(maximum) or maximum <= 0:
        raise ValueError("Assignment must have positive finite points_possible")
    roster = [
        {"id": str(s.id), "name": s.name}
        for s in course.get_students(include_names=True)
    ]
    if not roster:
        raise ValueError("Canvas roster is empty")
    if args.input_csv:
        text = args.input_csv.read_text(encoding="utf-8-sig")
        sheet_timezone = "America/Los_Angeles"
    else:
        text, sheet_timezone = download_sheet(
            args.sheet_url,
            args.google_client_secret,
            args.google_token_path,
            args.google_oauth_port,
        )
    tz = ZoneInfo(args.timezone or sheet_timezone)
    end = datetime.now(tz)
    start = end - timedelta(weeks=weeks)
    if args.start_date:
        start = datetime.strptime(args.start_date, "%Y-%m-%d").replace(tzinfo=tz)
        end = datetime.strptime(args.end_date, "%Y-%m-%d").replace(
            tzinfo=tz
        ) + timedelta(days=1, microseconds=-1)
    if start > end:
        raise ValueError("Start must not be after end")
    aliases = load_aliases(args.names_file, roster)
    plan = analyze(
        text,
        roster,
        aliases,
        args.class_name,
        args.project_name,
        start,
        end,
        tz,
        maximum,
        groups=load_groups(args.names_file),
    )
    for row in plan["rows"]:
        row["previous_score"] = assignment.assignment.get_submission(
            int(row["id"])
        ).score
    plan.update(
        {
            "aliases": aliases,
            "google_auth": {
                "client_secret": (
                    str(args.google_client_secret.expanduser().resolve())
                    if args.google_client_secret
                    else None
                ),
                "token_path": str(args.google_token_path.expanduser().resolve()),
            },
            "version": 1,
            "course_id": args.course_id,
            "assignment_id": args.assignment_id,
            "api_url": api_url,
            "maximum": maximum,
            "timezone": str(tz),
            "start": start.isoformat(),
            "end": end.isoformat(),
            "class_name": args.class_name,
            "project_name": args.project_name,
            "source_sha256": hashlib.sha256(text.encode()).hexdigest(),
        }
    )
    args.work_dir.mkdir(parents=True, exist_ok=True)
    (args.work_dir / ".gitignore").write_text("*\n")
    (args.work_dir / "responses.csv").write_bytes(text.encode("utf-8"))
    names = editable_names(roster, plan, args.names_file)
    (args.work_dir / "names.yaml").write_text(
        "# Move spellings from UNKNOWN under the correct Canvas student.\n"
        "# Numbers are occurrence counts for reference; matching uses the names only.\n"
        "# MULTIPLE_NAMES: review proposed students, then set approved: true.\n"
        + yaml.safe_dump(names, sort_keys=False, allow_unicode=True)
    )
    save_preview(plan, args.work_dir)
    preview(plan)
    print(
        f"Saved preview to {plan_path}. Use --push with the same destination and workspace to publish."
    )


if __name__ == "__main__":
    main()

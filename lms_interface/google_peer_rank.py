"""Google Forms front end for ranking-based peer review (``peer_rank``).

Every reviewer gets their own form: links to their papers (as Paper A, B, ...),
one ranking grid per criterion, and short written comments per paper. Grader
forms add a 0-100 score and author notes per paper. Creation is resumable:
the manifest is saved after every form, and rerunning skips finished forms.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from googleapiclient.http import MediaFileUpload

from lms_interface.google_peer_review import _services
from lms_interface.peer_rank import (
    GRADER_ROLE,
    STUDENT_ROLE,
    PeerRankError,
    _read_csv,
    _write_csv,
    load_workspace,
    paper_letters,
    read_assignments,
)

log = logging.getLogger(__name__)

MANIFEST = "google-peer-rank-forms.json"


def rank_labels(count: int) -> list[str]:
    def ordinal(n: int) -> str:
        suffix = (
            "th"
            if 10 <= n % 100 <= 20
            else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
        )
        return f"{n}{suffix}"

    labels = [ordinal(n) for n in range(1, count + 1)]
    labels[0] += " (best)"
    labels[-1] += " (worst)"
    return labels


def _load_manifest(work_dir: Path) -> dict[str, Any]:
    path = work_dir / MANIFEST
    if path.is_file():
        manifest: dict[str, Any] = json.loads(path.read_text())
        return manifest
    return {"folder": None, "papers": {}, "forms": {}}


def _save_manifest(work_dir: Path, manifest: dict[str, Any]) -> None:
    (work_dir / MANIFEST).write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def _form_items(
    config: dict[str, Any], codes: list[str], *, grader: bool
) -> tuple[list[dict[str, Any]], list[tuple[str, Any]]]:
    """Return createItem bodies and, in the same order, what each item holds."""
    labels = rank_labels(len(codes))
    items: list[dict[str, Any]] = []
    expected: list[tuple[str, Any]] = []
    for criterion in config["criteria"]:
        items.append(
            {
                "title": criterion["prompt"],
                "description": (
                    "Rank your papers from best to worst. Use each rank once."
                ),
                "questionGroupItem": {
                    "questions": [
                        {"required": True, "rowQuestion": {"title": f"Paper {code}"}}
                        for code in codes
                    ],
                    "grid": {
                        "columns": {
                            "type": "RADIO",
                            "options": [{"value": label} for label in labels],
                        }
                    },
                },
            }
        )
        expected.append(("grid", criterion["id"]))
    for code in codes:
        if grader:
            items.append(
                {
                    "title": f"Paper {code}: overall score (0-100)",
                    "questionItem": {
                        "question": {
                            "required": True,
                            "textQuestion": {"paragraph": False},
                        }
                    },
                }
            )
            expected.append(("score", code))
        for comment in config.get("comments") or []:
            items.append(
                {
                    "title": f"Paper {code}: {comment['prompt']}",
                    "questionItem": {
                        "question": {
                            "required": bool(comment.get("required", True))
                            and not grader,
                            "textQuestion": {"paragraph": True},
                        }
                    },
                }
            )
            expected.append(("comment", (comment["id"], code)))
        if grader:
            items.append(
                {
                    "title": f"Paper {code}: notes for the author (optional)",
                    "questionItem": {
                        "question": {
                            "required": False,
                            "textQuestion": {"paragraph": True},
                        }
                    },
                }
            )
            expected.append(("note", code))
    return items, expected


def _publish(forms: Any, form_id: str) -> None:
    try:
        forms.forms().setPublishSettings(
            formId=form_id,
            body={
                "publishSettings": {
                    "publishState": {"isPublished": True, "isAcceptingResponses": True}
                },
                "updateMask": "publishState",
            },
        ).execute()
    except Exception as exc:  # Older client libraries / legacy forms.
        log.warning(
            "Could not set publish state for form %s (%s); check it opens.",
            form_id,
            exc,
        )


def _create_form(
    drive: Any,
    forms: Any,
    *,
    folder_id: str,
    title: str,
    description: str,
    items: list[dict[str, Any]],
) -> tuple[str, str, list[dict[str, Any]]]:
    form = forms.forms().create(body={"info": {"title": title}}).execute()
    form_id = form["formId"]
    drive.files().update(
        fileId=form_id, addParents=folder_id, body={"name": title}
    ).execute()
    requests: list[dict[str, Any]] = [
        {
            "updateFormInfo": {
                "info": {"description": description},
                "updateMask": "description",
            }
        }
    ]
    requests += [
        {"createItem": {"item": item, "location": {"index": index}}}
        for index, item in enumerate(items)
    ]
    forms.forms().batchUpdate(formId=form_id, body={"requests": requests}).execute()
    _publish(forms, form_id)
    detail = forms.forms().get(formId=form_id).execute()
    return form_id, detail.get("responderUri", ""), detail.get("items", [])


def _question_map(
    returned: list[dict[str, Any]], expected: list[tuple[str, Any]], codes: list[str]
) -> dict[str, list[Any]]:
    if len(returned) != len(expected):
        raise PeerRankError("Google Forms returned an unexpected number of items.")
    questions: dict[str, list[Any]] = {}
    for item, (kind, meta) in zip(returned, expected):
        if kind == "grid":
            rows = item["questionGroupItem"]["questions"]
            for code, row in zip(codes, rows):
                questions[row["questionId"]] = ["rank", meta, code]
        elif kind == "score":
            questions[item["questionItem"]["question"]["questionId"]] = [
                "score",
                None,
                meta,
            ]
        elif kind == "note":
            questions[item["questionItem"]["question"]["questionId"]] = [
                "note",
                None,
                meta,
            ]
        else:
            comment_id, code = meta
            questions[item["questionItem"]["question"]["questionId"]] = [
                "comment",
                comment_id,
                code,
            ]
    return questions


def _upload_papers(
    drive: Any, work_dir: Path, manifest: dict[str, Any], pdf_ids: set[str], share: str
) -> None:
    folder_id = manifest["folder"]["id"]
    for pdf_id in sorted(pdf_ids - set(manifest["papers"])):
        uploaded = (
            drive.files()
            .create(
                body={"name": f"{pdf_id}.pdf", "parents": [folder_id]},
                media_body=MediaFileUpload(
                    str(work_dir / "papers" / f"{pdf_id}.pdf"),
                    mimetype="application/pdf",
                ),
                fields="id,webViewLink",
            )
            .execute()
        )
        if share == "anyone":
            permission = {"type": "anyone", "role": "reader"}
        else:
            permission = {"type": "domain", "role": "reader", "domain": share}
        drive.permissions().create(fileId=uploaded["id"], body=permission).execute()
        manifest["papers"][pdf_id] = {
            "file_id": uploaded["id"],
            "link": uploaded["webViewLink"],
        }
        _save_manifest(work_dir, manifest)


def create_rank_forms(
    work_dir: Path,
    client_secret: Path,
    token_path: Path,
    port: int = 8765,
    *,
    share: str = "anyone",
    extra_grader_pdf_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Create (or resume creating) every reviewer and grader form.

    ``share`` controls who can open the paper PDFs: ``anyone`` with the link,
    or a Google Workspace domain name. ``extra_grader_pdf_ids`` adds a new
    grader form per grader covering just those papers.
    """
    config = load_workspace(work_dir)
    drive, forms = _services(client_secret, token_path, port)
    manifest = _load_manifest(work_dir)
    manifest["google_auth"] = {
        "client_secret": str(Path(client_secret).expanduser().resolve()),
        "token_path": str(Path(token_path).expanduser().resolve()),
    }
    if manifest["folder"] is None:
        manifest["folder"] = (
            drive.files()
            .create(
                body={
                    "name": f"{config['name']} (peer ranking)",
                    "mimeType": "application/vnd.google-apps.folder",
                },
                fields="id,webViewLink",
            )
            .execute()
        )
        _save_manifest(work_dir, manifest)

    targets: list[tuple[str, str, str, dict[str, str]]] = []
    for reviewer_id, papers in read_assignments(work_dir).items():
        targets.append((f"student-{reviewer_id}", STUDENT_ROLE, reviewer_id, papers))
    sample = list(config["grader_sample"])
    batches = [("sample", sample)]
    if extra_grader_pdf_ids:
        unknown = set(extra_grader_pdf_ids) - {
            row["pdf_id"] for row in _read_csv(work_dir / "papers.csv")
        }
        if unknown:
            raise PeerRankError(f"Unknown pdf ids: {', '.join(sorted(unknown))}")
        existing = sum(
            key.startswith("grader-extra") for key in manifest["forms"]
        ) // max(1, len(config["graders"]))
        batches.append((f"extra{existing + 1}", list(extra_grader_pdf_ids)))
    for grader in config["graders"]:
        for batch_name, pdf_ids in batches:
            codes = paper_letters(len(pdf_ids))
            key = f"grader-{batch_name}-{grader}"
            targets.append(
                (key, GRADER_ROLE, f"{grader}:{batch_name}", dict(zip(codes, pdf_ids)))
            )

    _upload_papers(
        drive,
        work_dir,
        manifest,
        {pdf_id for _, _, _, papers in targets for pdf_id in papers.values()},
        share,
    )

    for key, role, respondent_id, papers in targets:
        if key in manifest["forms"]:
            continue
        codes = sorted(papers)
        grader = role == GRADER_ROLE
        items, expected = _form_items(config, codes, grader=grader)
        links = "\n".join(
            f"Paper {code}: {manifest['papers'][papers[code]]['link']}"
            for code in codes
        )
        intro = config.get("instructions") or (
            "Read each paper below, then rank them on each criterion. Rankings are "
            "relative: the best of your papers is 1st even if all of them are strong."
        )
        if grader:
            intro += (
                "\n\nGrader form: also give each paper an overall score from 0 to 100."
            )
        title = (
            f"{config['name']}: grader {respondent_id}"
            if grader
            else f"{config['name']}: your review"
        )
        form_id, responder_uri, returned = _create_form(
            drive,
            forms,
            folder_id=manifest["folder"]["id"],
            title=title,
            description=f"{intro}\n\n{links}",
            items=items,
        )
        manifest["forms"][key] = {
            "role": role,
            "respondent_id": respondent_id,
            "form_id": form_id,
            "responder_uri": responder_uri,
            "papers": papers,
            "rank_labels": {
                label: rank for rank, label in enumerate(rank_labels(len(codes)), 1)
            },
            "questions": _question_map(returned, expected, codes),
        }
        _save_manifest(work_dir, manifest)
        log.info("Created %s form %s", role, key)
    return manifest


def import_rank_responses(
    work_dir: Path, client_secret: Path, token_path: Path, port: int = 8765
) -> dict[str, int]:
    """Pull the latest response of every form into the workspace CSVs.

    Grader rows in ``grader-scores.csv`` that were edited by hand are replaced
    only when the form has a response for that paper.
    """
    manifest = _load_manifest(work_dir)
    if not manifest["forms"]:
        raise PeerRankError("This workspace has no Google Forms yet.")
    _, forms = _services(client_secret, token_path, port)
    ranking_rows: list[dict[str, Any]] = []
    comment_rows: list[dict[str, Any]] = []
    grader_rows: dict[tuple[str, str], dict[str, Any]] = {
        (row["grader"], row["pdf_id"]): row
        for row in _read_csv(work_dir / "grader-scores.csv")
    }
    counts = {"responded": 0, "missing": 0}
    for entry in manifest["forms"].values():
        responses = (
            forms.forms()
            .responses()
            .list(formId=entry["form_id"])
            .execute()
            .get("responses", [])
        )
        if not responses:
            counts["missing"] += 1
            continue
        counts["responded"] += 1
        latest = max(
            responses, key=lambda response: response.get("lastSubmittedTime", "")
        )
        role, respondent = entry["role"], entry["respondent_id"]
        grader_name = respondent.split(":", 1)[0]
        for question_id, answer in latest.get("answers", {}).items():
            if question_id not in entry["questions"]:
                continue
            kind, meta, code = entry["questions"][question_id]
            values = answer.get("textAnswers", {}).get("answers", [])
            value = values[0].get("value", "").strip() if values else ""
            pdf_id = entry["papers"][code]
            if kind == "rank" and value in entry["rank_labels"]:
                ranking_rows.append(
                    {
                        "role": role,
                        "respondent_id": respondent,
                        "criterion_id": meta,
                        "pdf_id": pdf_id,
                        "rank": entry["rank_labels"][value],
                    }
                )
            elif kind == "comment" and value:
                comment_rows.append(
                    {
                        "role": role,
                        "respondent_id": respondent,
                        "pdf_id": pdf_id,
                        "question_id": meta,
                        "text": value,
                    }
                )
            elif kind in ("score", "note"):
                row = grader_rows.setdefault(
                    (grader_name, pdf_id),
                    {"grader": grader_name, "pdf_id": pdf_id, "score": "", "notes": ""},
                )
                row["score" if kind == "score" else "notes"] = value
    _write_csv(
        work_dir / "rankings.csv",
        ranking_rows,
        ["role", "respondent_id", "criterion_id", "pdf_id", "rank"],
    )
    _write_csv(
        work_dir / "comments.csv",
        comment_rows,
        ["role", "respondent_id", "pdf_id", "question_id", "text"],
    )
    _write_csv(
        work_dir / "grader-scores.csv",
        sorted(grader_rows.values(), key=lambda row: (row["pdf_id"], row["grader"])),
        ["grader", "pdf_id", "score", "notes"],
    )
    return counts


def form_links(work_dir: Path) -> dict[str, dict[str, str]]:
    """key -> {role, respondent_id, responder_uri} for distributing links."""
    return {
        key: {
            "role": entry["role"],
            "respondent_id": entry["respondent_id"],
            "responder_uri": entry["responder_uri"],
        }
        for key, entry in _load_manifest(work_dir)["forms"].items()
    }


def saved_auth(work_dir: Path) -> dict[str, str]:
    return _load_manifest(work_dir).get("google_auth") or {}

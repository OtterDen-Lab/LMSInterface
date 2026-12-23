from __future__ import annotations

import csv
import random
from pathlib import Path

import pytest
import yaml

from lms_interface.peer_rank import (
    Comparisons,
    PeerRankError,
    bradley_terry,
    create_rank_workspace,
    finalize_rank_workspace,
    plan_rank_push,
    read_assignments,
    theil_sen,
)
from lms_interface.peer_review import ReviewDocument

RUBRIC = {
    "name": "PA5 Peer Review",
    "reviews_per_student": 3,
    "grader_sample_size": 5,
    "graders": ["instructor", "ta"],
    "criteria": [
        {"id": "evidence", "prompt": "Claims are backed by evidence", "weight": 2},
        {"id": "clarity", "prompt": "Clear writing"},
        {"id": "decisions", "prompt": "Design choices are explained"},
    ],
    "comments": [
        {"id": "liked", "prompt": "What worked well?"},
        {"id": "summary", "prompt": "Summarize", "visible_to_author": False},
    ],
}


def _read(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as file:
        return list(csv.DictReader(file))


def _write(path: Path, rows: list[dict], fields: list[str]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def test_bradley_terry_recovers_order_and_stays_finite():
    comparisons = Comparisons()
    comparisons.add_ranking({"a": 1, "b": 2, "c": 3}, 1)
    comparisons.add_ranking({"a": 1, "b": 2}, 1)
    comparisons.add_ranking({"b": 1, "c": 2}, 1)
    strengths = bradley_terry(["a", "b", "c", "d"], comparisons)
    assert strengths["a"] > strengths["b"] > strengths["c"]
    assert all(abs(value) < 10 for value in strengths.values())
    assert strengths["d"] == pytest.approx(0, abs=1e-6)  # unseen item stays neutral


def test_ties_split_the_win():
    comparisons = Comparisons()
    comparisons.add_ranking({"a": 1, "b": 1}, 2)
    assert comparisons.wins[("a", "b")] == comparisons.wins[("b", "a")] == 1


def test_theil_sen_ignores_one_outlier():
    points = [(0, 50), (1, 60), (2, 70), (3, 80), (4, 10)]
    intercept, slope = theil_sen(points)
    assert slope == pytest.approx(10)
    assert intercept == pytest.approx(50)


def _simulated_workspace(tmp_path: Path, *, seed: int = 1):
    """30 papers with known quality; students rank noisily, graders score truly."""
    rng = random.Random(seed)
    rubric_path = tmp_path / "rubric.yaml"
    rubric_path.write_text(yaml.safe_dump(RUBRIC))
    owners = list(range(100, 130))
    documents = [
        ReviewDocument(f"{owner}.pdf", f"paper {owner}".encode(), owner_id=owner)
        for owner in owners
    ]
    work_dir = tmp_path / "ws"
    config = create_rank_workspace(
        work_dir=work_dir,
        documents=documents,
        reviewer_ids=owners,
        rubric_path=rubric_path,
        course_id=1,
        source_assignment_id=2,
        seed=seed,
    )
    papers = {
        row["pdf_id"]: int(row["submitter_id"])
        for row in _read(work_dir / "papers.csv")
    }
    true_grade = {pdf_id: 45 + (owner - 100) * 1.8 for pdf_id, owner in papers.items()}

    rankings, comments = [], []
    careless = {str(owner) for owner in owners[::10]}  # rank everything backwards
    for reviewer_id, assigned in read_assignments(work_dir).items():
        for criterion in config["criteria"]:
            noisy = {
                pdf_id: true_grade[pdf_id] + rng.gauss(0, 8)
                for pdf_id in assigned.values()
            }
            order = sorted(noisy, key=noisy.get, reverse=reviewer_id not in careless)
            rankings += [
                {
                    "role": "student",
                    "respondent_id": reviewer_id,
                    "criterion_id": criterion["id"],
                    "pdf_id": pdf_id,
                    "rank": rank,
                }
                for rank, pdf_id in enumerate(order, 1)
            ]
        for pdf_id in assigned.values():
            for question_id in ("liked", "summary"):
                comments.append(
                    {
                        "role": "student",
                        "respondent_id": reviewer_id,
                        "pdf_id": pdf_id,
                        "question_id": question_id,
                        "text": f"{question_id} {pdf_id}",
                    }
                )
    sample = config["grader_sample"]
    for grader in config["graders"]:
        order = sorted(sample, key=true_grade.get, reverse=True)
        for criterion in config["criteria"]:
            rankings += [
                {
                    "role": "grader",
                    "respondent_id": f"{grader}:sample",
                    "criterion_id": criterion["id"],
                    "pdf_id": pdf_id,
                    "rank": rank,
                }
                for rank, pdf_id in enumerate(order, 1)
            ]
    _write(
        work_dir / "rankings.csv",
        rankings,
        ["role", "respondent_id", "criterion_id", "pdf_id", "rank"],
    )
    _write(
        work_dir / "comments.csv",
        comments,
        ["role", "respondent_id", "pdf_id", "question_id", "text"],
    )
    _write(
        work_dir / "grader-scores.csv",
        [
            {
                "grader": "instructor",
                "pdf_id": pdf_id,
                "score": f"{true_grade[pdf_id]:.0f}",
                "notes": "Nice plots" if index == 0 else "",
            }
            for index, pdf_id in enumerate(sample)
        ],
        ["grader", "pdf_id", "score", "notes"],
    )
    return work_dir, true_grade, papers, careless


def test_workspace_assigns_full_sets_without_self_review(tmp_path: Path):
    work_dir, _, papers, _ = _simulated_workspace(tmp_path)
    for reviewer_id, assigned in read_assignments(work_dir).items():
        assert sorted(assigned) == ["A", "B", "C"]
        assert all(papers[pdf_id] != int(reviewer_id) for pdf_id in assigned.values())
    with pytest.raises(PeerRankError):
        create_rank_workspace(
            work_dir=work_dir,
            documents=[],
            reviewer_ids=[],
            rubric_path=tmp_path / "rubric.yaml",
            course_id=1,
            source_assignment_id=2,
        )


def test_finalize_recovers_true_grades_and_penalizes_careless_reviewers(tmp_path: Path):
    work_dir, true_grade, papers, careless = _simulated_workspace(tmp_path)
    outputs = finalize_rank_workspace(work_dir)

    grades = {row["pdf_id"]: row for row in _read(outputs["proposed_paper_grades"])}
    errors = [
        abs(float(row["proposed_grade_percent"]) - true_grade[pdf_id])
        for pdf_id, row in grades.items()
    ]
    assert sum(errors) / len(errors) < 9
    assert all(
        0 <= float(row["proposed_grade_percent"]) <= 100 for row in grades.values()
    )
    assert {row["status"] for row in grades.values()} == {
        "grader_sample",
        "peer_ranked",
    }

    participation = {row["reviewer_id"]: row for row in _read(outputs["participation"])}

    def mean_grade(reviewers):
        values = [
            float(participation[r]["proposed_participation_percent"]) for r in reviewers
        ]
        return sum(values) / len(values)

    careful = set(participation) - careless
    assert mean_grade(careful) > 95
    assert mean_grade(careless) < mean_grade(careful) - 10
    assert all(
        float(participation[r]["proposed_participation_percent"]) >= 60
        for r in careless
    )
    assert any(participation[r]["reviewer_note"] for r in careless)
    # Backwards rankers are down-weighted in the consensus.
    assert all(float(participation[r]["consensus_weight"]) < 0.2 for r in careless)

    sample_pdf = next(
        pdf for pdf, row in grades.items() if row["status"] == "grader_sample"
    )
    feedback = (outputs["feedback"] / f"{sample_pdf}.md").read_text()
    assert "liked" in feedback and "Summarize" not in feedback
    assert "summary" not in feedback
    # Grader scores themselves never reach students.
    for path in list(outputs["feedback"].iterdir()) + list(
        outputs["reviewer_feedback"].iterdir()
    ):
        assert "grader" not in path.read_text().lower()

    plan = plan_rank_push(work_dir)
    assert len(plan["papers"]) == len(papers)
    assert len(plan["reviewers"]) == len(papers)
    feedback_by_user = {str(uid): fb for uid, _, fb in plan["reviewers"]}
    assert any("differed most" in feedback_by_user[r] for r in careless)


def test_manual_override_and_note_edits_are_used_at_push(tmp_path: Path):
    work_dir, _, _, _ = _simulated_workspace(tmp_path)
    outputs = finalize_rank_workspace(work_dir)
    rows = _read(outputs["participation"])
    rows[0]["manual_override_percent"] = "100"
    rows[0]["reviewer_note"] = "Great job."
    _write(outputs["participation"], rows, list(rows[0]))
    plan = plan_rank_push(work_dir)
    user_id, score, feedback = next(
        r for r in plan["reviewers"] if r[0] == int(rows[0]["reviewer_id"])
    )
    assert score == 100
    assert feedback.rstrip().endswith("Great job.")


def test_finalize_requires_two_grader_scores(tmp_path: Path):
    work_dir, _, _, _ = _simulated_workspace(tmp_path)
    rows = _read(work_dir / "grader-scores.csv")[:1]
    _write(work_dir / "grader-scores.csv", rows, ["grader", "pdf_id", "score", "notes"])
    with pytest.raises(PeerRankError, match="at least two"):
        finalize_rank_workspace(work_dir)


def test_google_forms_round_trip_with_fake_services(tmp_path: Path, monkeypatch):
    from unittest.mock import MagicMock

    from lms_interface import google_peer_rank

    work_dir, _, _, _ = _simulated_workspace(tmp_path)
    for name in ("rankings.csv", "comments.csv", "grader-scores.csv"):
        (work_dir / name).unlink()
    (work_dir / "papers").mkdir(exist_ok=True)

    drive = MagicMock()
    drive.files.return_value.create.return_value.execute.side_effect = lambda: {
        "id": "file",
        "webViewLink": "https://drive/file",
    }
    created: dict[str, list] = {}
    counter = iter(range(10_000))

    class FakeForms:
        def forms(self):
            return self

        def create(self, body):
            form_id = f"form{next(counter)}"
            return MagicMock(execute=lambda: {"formId": form_id})

        def batchUpdate(self, formId, body):
            created[formId] = [r["createItem"]["item"] for r in body["requests"][1:]]
            return MagicMock(execute=lambda: {})

        def setPublishSettings(self, formId, body):
            assert body["publishSettings"]["publishState"]["isAcceptingResponses"]
            return MagicMock(execute=lambda: {})

        def get(self, formId):
            items = []
            for index, item in enumerate(created[formId]):
                if "questionGroupItem" in item:
                    rows = [
                        {"questionId": f"{formId}-{index}-{row}"}
                        for row in range(len(item["questionGroupItem"]["questions"]))
                    ]
                    items.append({"questionGroupItem": {"questions": rows}})
                else:
                    items.append(
                        {
                            "questionItem": {
                                "question": {"questionId": f"{formId}-{index}"}
                            }
                        }
                    )
            return MagicMock(
                execute=lambda: {
                    "responderUri": f"https://forms/{formId}",
                    "items": items,
                }
            )

        def responses(self):
            return self

        def list(self, formId):
            # Answer every question: grids in paper order, text with fixed values.
            answers = {}
            entry = next(
                e for e in manifest_ref["forms"].values() if e["form_id"] == formId
            )
            labels = {rank: label for label, rank in entry["rank_labels"].items()}
            codes = sorted(entry["papers"])
            for question_id, (kind, _, code) in entry["questions"].items():
                value = {
                    "rank": labels.get(codes.index(code) + 1),
                    "score": "80",
                    "note": "",
                    "comment": "Looks good",
                }[kind]
                answers[question_id] = {"textAnswers": {"answers": [{"value": value}]}}
            return MagicMock(
                execute=lambda: {
                    "responses": [{"lastSubmittedTime": "t", "answers": answers}]
                }
            )

    monkeypatch.setattr(google_peer_rank, "_services", lambda *a: (drive, FakeForms()))
    monkeypatch.setattr(google_peer_rank, "MediaFileUpload", lambda *a, **k: None)
    manifest_ref: dict = {}
    manifest = google_peer_rank.create_rank_forms(
        work_dir, tmp_path / "s.json", tmp_path / "t.json"
    )
    manifest_ref.update(manifest)
    students = [e for e in manifest["forms"].values() if e["role"] == "student"]
    graders = [e for e in manifest["forms"].values() if e["role"] == "grader"]
    assert len(students) == 30 and len(graders) == 2
    # 3 criteria grids + 2 comments x 3 papers for students.
    assert len(created[students[0]["form_id"]]) == 3 + 2 * 3
    grid = created[students[0]["form_id"]][0]["questionGroupItem"]
    assert [row["rowQuestion"]["title"] for row in grid["questions"]] == [
        "Paper A",
        "Paper B",
        "Paper C",
    ]
    assert grid["grid"]["columns"]["options"][0]["value"] == "1st (best)"

    # Rerunning creates nothing new.
    before = len(created)
    google_peer_rank.create_rank_forms(
        work_dir, tmp_path / "s.json", tmp_path / "t.json"
    )
    assert len(created) == before

    counts = google_peer_rank.import_rank_responses(
        work_dir, tmp_path / "s.json", tmp_path / "t.json"
    )
    assert counts == {"responded": 32, "missing": 0}
    rankings = _read(work_dir / "rankings.csv")
    assert len([r for r in rankings if r["role"] == "student"]) == 30 * 3 * 3
    scores = _read(work_dir / "grader-scores.csv")
    assert len(scores) == 2 * 5 and {r["score"] for r in scores} == {"80"}

"""Ranking-based peer review: students rank papers, graders set the grade scale.

Flow (see ``lms-interface-helper peer-rank --help``):

1. ``create_rank_workspace`` downloads the source PDFs, gives every student
   ``reviews_per_student`` papers under neutral per-student letters, and picks
   a random grader sample.
2. Google Forms (``google_peer_rank``) collect, per form, one best-to-worst
   ranking per criterion plus short written comments. Grader forms add a
   0-100 score per paper.
3. ``finalize_rank_workspace`` turns every ranking into weighted pairwise
   comparisons, fits Bradley-Terry strengths per criterion, combines them with
   the (editable) criterion weights, and maps strength to a grade with a
   Theil-Sen fit against the grader scores, extrapolated and clamped to 0-100.
   Reviewers lose up to ``max_accuracy_penalty_percent`` for ordering papers
   against the final grades when those grades differ by more than
   ``accuracy_tolerance_points``.

Grader scores are never written into anything students see.
"""

from __future__ import annotations

import csv
import itertools
import logging
import math
import random
import statistics
import string
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from lms_interface.peer_review import ReviewDocument

log = logging.getLogger(__name__)

WORKSPACE_FILE = "peer-rank-workspace.yaml"
STUDENT_ROLE = "student"
GRADER_ROLE = "grader"

DEFAULT_SCORING: dict[str, Any] = {
    # Weight of one grader ranking relative to one student ranking in the
    # strength model. Default 0: grader *scores* already pin the sample papers,
    # and also counting grader rankings makes those papers look extreme, which
    # (in simulation) compressed every other grade to ~50% of its true spread.
    "grader_weight": 0.0,
    # Pairs whose final grades differ by no more than this are not counted
    # against a reviewer (≈0.5 on the old 1-4 Likert scale mapped to 40-100).
    "accuracy_tolerance_points": 10.0,
    # Ordering every countable pair backwards costs this share of the grade.
    "max_accuracy_penalty_percent": 40.0,
    # Rounds of reweighting reviewers by agreement with the consensus, and the
    # weight given to a reviewer who agrees no better than chance.
    "reliability_iterations": 3,
    "reliability_floor": 0.0,
    # Completion credit split between ranking grids and written comments.
    "ranking_completion_weight_percent": 70.0,
    "written_completion_weight_percent": 30.0,
}


class PeerRankError(Exception):
    """A user-facing problem with a ranking workspace."""


# --------------------------------------------------------------------------- #
# Rubric and workspace
# --------------------------------------------------------------------------- #


def load_rank_rubric(path: Path) -> dict[str, Any]:
    rubric = yaml.safe_load(path.read_text())
    if not isinstance(rubric, dict):
        raise PeerRankError(f"Rubric '{path}' must be a YAML mapping.")
    criteria = rubric.get("criteria") or []
    if len(criteria) < 1:
        raise PeerRankError("Rubric needs at least one ranking criterion.")
    ids = [str(criterion.get("id", "")) for criterion in criteria]
    comment_ids = [str(c.get("id", "")) for c in rubric.get("comments") or []]
    if (
        not all(ids)
        or not all(comment_ids)
        or len(set(ids + comment_ids)) != len(ids + comment_ids)
    ):
        raise PeerRankError(
            "Rubric criterion and comment ids must be unique and non-empty."
        )
    if int(rubric.get("reviews_per_student", 3)) < 2:
        raise PeerRankError("reviews_per_student must be at least 2 to rank papers.")
    return rubric


def load_workspace(work_dir: Path) -> dict[str, Any]:
    path = work_dir / WORKSPACE_FILE
    if not path.is_file():
        raise PeerRankError(f"No peer-rank workspace found at '{path}'.")
    config = yaml.safe_load(path.read_text())
    if not isinstance(config, dict):
        raise PeerRankError(f"'{path}' must be a YAML mapping.")
    return config


def save_workspace(work_dir: Path, config: dict[str, Any]) -> None:
    (work_dir / WORKSPACE_FILE).write_text(
        yaml.safe_dump(config, sort_keys=False), encoding="utf-8"
    )


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open(encoding="utf-8-sig", newline="") as file:
        return list(csv.DictReader(file))


def _write_csv(path: Path, rows: list[dict[str, Any]], fieldnames: list[str]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def paper_letters(count: int) -> list[str]:
    letters = list(string.ascii_uppercase)
    if count > len(letters):
        raise PeerRankError("At most 26 papers can be ranked on one form.")
    return letters[:count]


def allocate_rankings(
    documents: list[ReviewDocument],
    reviewer_ids: list[int],
    per_reviewer: int,
    rng: random.Random,
) -> dict[int, list[int]]:
    """Give every reviewer exactly ``per_reviewer`` papers, never their own.

    Each pick goes to the least-covered eligible papers, so coverage differs
    by at most about one review across papers.
    """
    coverage = [0] * len(documents)
    allocation: dict[int, list[int]] = {}
    order = list(reviewer_ids)
    rng.shuffle(order)
    for reviewer_id in order:
        chosen: list[int] = []
        for _ in range(per_reviewer):
            eligible = [
                index
                for index, document in enumerate(documents)
                if document.owner_id != reviewer_id and index not in chosen
            ]
            lowest = min(coverage[index] for index in eligible)
            pick = rng.choice(
                [index for index in eligible if coverage[index] == lowest]
            )
            chosen.append(pick)
            coverage[pick] += 1
        allocation[reviewer_id] = sorted(chosen)
    return allocation


def create_rank_workspace(
    *,
    work_dir: Path,
    documents: list[ReviewDocument],
    reviewer_ids: list[int],
    rubric_path: Path,
    course_id: int,
    source_assignment_id: int,
    seed: int = 0,
) -> dict[str, Any]:
    """Write a self-contained workspace: papers, assignments, grader sample."""
    if (work_dir / WORKSPACE_FILE).exists():
        raise PeerRankError(
            f"'{work_dir}' already holds a peer-rank workspace; "
            "choose a new --work-dir."
        )
    rubric = load_rank_rubric(rubric_path)
    reviews_per_student = int(rubric.get("reviews_per_student", 3))
    usable = [document for document in documents if document.owner_id is not None]
    if len(usable) < reviews_per_student + 1:
        raise PeerRankError(
            "Not enough submitted papers to give every reviewer a full set."
        )
    digests = [document.short_digest for document in usable]
    if len(set(digests)) != len(digests):
        raise PeerRankError("Two submissions have identical PDFs; resolve that first.")

    rng = random.Random(seed)
    allocation = allocate_rankings(usable, reviewer_ids, reviews_per_student, rng)
    work_dir.mkdir(parents=True, exist_ok=True)
    papers_dir = work_dir / "papers"
    papers_dir.mkdir(exist_ok=True)
    for document in usable:
        (papers_dir / f"{document.short_digest}.pdf").write_bytes(document.content)
    _write_csv(
        work_dir / "papers.csv",
        [
            {
                "pdf_id": document.short_digest,
                "submitter_id": document.owner_id,
                "filename": document.filename,
            }
            for document in usable
        ],
        ["pdf_id", "submitter_id", "filename"],
    )

    assignment_rows = []
    for reviewer_id in sorted(allocation):
        papers = [usable[index].short_digest for index in allocation[reviewer_id]]
        rng.shuffle(papers)
        for letter, pdf_id in zip(paper_letters(len(papers)), papers):
            assignment_rows.append(
                {"reviewer_id": reviewer_id, "paper_code": letter, "pdf_id": pdf_id}
            )
    _write_csv(
        work_dir / "assignments.csv",
        assignment_rows,
        ["reviewer_id", "paper_code", "pdf_id"],
    )

    sample_size = min(int(rubric.get("grader_sample_size", 5)), len(usable))
    sample = sorted(rng.sample(digests, sample_size))

    scoring = {**DEFAULT_SCORING, **(rubric.get("scoring") or {})}
    config = {
        "course_id": course_id,
        "source_assignment_id": source_assignment_id,
        "rubric_path": str(rubric_path.resolve()),
        "name": str(rubric.get("name") or "Peer review"),
        "instructions": str(rubric.get("instructions") or ""),
        "reviews_per_student": reviews_per_student,
        "criteria": [
            {
                "id": str(criterion["id"]),
                "prompt": str(criterion["prompt"]),
                "weight": float(criterion.get("weight", 1)),
            }
            for criterion in rubric["criteria"]
        ],
        "comments": [
            {
                "id": str(comment["id"]),
                "prompt": str(comment["prompt"]),
                "visible_to_author": bool(comment.get("visible_to_author", True)),
                "required": bool(comment.get("required", True)),
            }
            for comment in rubric.get("comments") or []
        ],
        "graders": [str(grader) for grader in rubric.get("graders") or ["instructor"]],
        "grader_sample": sample,
        "scoring": scoring,
        "canvas": {
            "review_assignment_id": None,
            "points_possible": rubric.get("points_possible", 10),
        },
        "seed": seed,
    }
    save_workspace(work_dir, config)
    return config


def read_assignments(work_dir: Path) -> dict[str, dict[str, str]]:
    """reviewer_id -> {paper_code: pdf_id}."""
    assignments: dict[str, dict[str, str]] = defaultdict(dict)
    for row in _read_csv(work_dir / "assignments.csv"):
        assignments[row["reviewer_id"]][row["paper_code"]] = row["pdf_id"]
    return dict(assignments)


# --------------------------------------------------------------------------- #
# Statistics
# --------------------------------------------------------------------------- #


@dataclass
class Comparisons:
    """Weighted pairwise outcomes: wins[(a, b)] is a's weight of wins over b."""

    wins: dict[tuple[str, str], float] = field(
        default_factory=lambda: defaultdict(float)
    )

    def add_ranking(self, ranks: dict[str, int], weight: float) -> None:
        for a, b in itertools.combinations(sorted(ranks), 2):
            if ranks[a] < ranks[b]:
                self.wins[(a, b)] += weight
            elif ranks[b] < ranks[a]:
                self.wins[(b, a)] += weight
            else:
                self.wins[(a, b)] += weight / 2
                self.wins[(b, a)] += weight / 2


def bradley_terry(
    items: list[str],
    comparisons: Comparisons,
    *,
    prior_weight: float = 0.5,
    iterations: int = 2000,
    tolerance: float = 1e-9,
) -> dict[str, float]:
    """Log-strengths via the MM algorithm (Hunter 2004).

    Every item also plays ``prior_weight`` of a win and a loss against a fixed
    reference of strength 1, which keeps all-win/all-loss items finite and
    pulls thinly compared items toward the middle.
    """
    strength = {item: 1.0 for item in items}
    totals: dict[str, float] = {item: prior_weight for item in items}
    pair_counts: dict[str, dict[str, float]] = {
        item: defaultdict(float) for item in items
    }
    for (winner, loser), weight in comparisons.wins.items():
        if winner not in strength or loser not in strength:
            continue
        totals[winner] += weight
        pair_counts[winner][loser] += weight
        pair_counts[loser][winner] += weight
    for _ in range(iterations):
        delta = 0.0
        for item in items:
            denominator = 2 * prior_weight / (strength[item] + 1.0)
            for other, count in pair_counts[item].items():
                denominator += count / (strength[item] + strength[other])
            updated = totals[item] / denominator
            delta = max(delta, abs(math.log(updated) - math.log(strength[item])))
            strength[item] = updated
        if delta < tolerance:
            break
    return {item: math.log(value) for item, value in strength.items()}


def theil_sen(points: list[tuple[float, float]]) -> tuple[float, float]:
    """Return (intercept, slope) of the median-of-pairwise-slopes line."""
    slopes = [
        (y2 - y1) / (x2 - x1)
        for (x1, y1), (x2, y2) in itertools.combinations(points, 2)
        if x2 != x1
    ]
    if not slopes:
        raise PeerRankError(
            "Grader-scored papers need at least two different peer strengths to "
            "set the grade scale."
        )
    slope = statistics.median(slopes)
    intercept = statistics.median(y - slope * x for x, y in points)
    return intercept, slope


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def _fmt(value: float | None, digits: int = 2) -> str:
    return "" if value is None else f"{value:.{digits}f}"


def _tercile(rank_fraction: float) -> str:
    if rank_fraction < 1 / 3:
        return "top third"
    if rank_fraction < 2 / 3:
        return "middle third"
    return "bottom third"


# --------------------------------------------------------------------------- #
# Finalize
# --------------------------------------------------------------------------- #


def finalize_rank_workspace(work_dir: Path) -> dict[str, Path]:
    """Compute proposed grades, participation, and feedback drafts locally."""
    config = load_workspace(work_dir)
    scoring = {**DEFAULT_SCORING, **(config.get("scoring") or {})}
    criteria = config["criteria"]
    criterion_ids = [criterion["id"] for criterion in criteria]
    total_weight = sum(float(criterion.get("weight", 1)) for criterion in criteria)
    if total_weight <= 0:
        raise PeerRankError("Criterion weights must sum to a positive number.")
    weights = {
        criterion["id"]: float(criterion.get("weight", 1)) / total_weight
        for criterion in criteria
    }

    papers = {row["pdf_id"]: row for row in _read_csv(work_dir / "papers.csv")}
    paper_ids = sorted(papers)
    assignments = read_assignments(work_dir)
    rankings = _read_csv(work_dir / "rankings.csv")
    comments = _read_csv(work_dir / "comments.csv")
    grader_scores = _read_csv(work_dir / "grader-scores.csv")
    if not rankings:
        raise PeerRankError(
            "No rankings found; import the Google Forms responses first."
        )

    # (role, respondent, criterion) -> {pdf_id: rank}
    ranking_sets: dict[tuple[str, str, str], dict[str, int]] = defaultdict(dict)
    for row in rankings:
        try:
            rank = int(row["rank"])
        except (KeyError, ValueError):
            continue
        ranking_sets[(row["role"], row["respondent_id"], row["criterion_id"])][
            row["pdf_id"]
        ] = rank

    # Fit, score each reviewer's agreement with the fit, refit with those
    # agreements as weights. Reviewers who rank at random drift toward zero
    # weight; ones who rank backwards are excluded rather than inverted.
    reliability: dict[str, float] = defaultdict(lambda: 1.0)
    for _ in range(int(scoring["reliability_iterations"]) + 1):
        per_criterion = {cid: Comparisons() for cid in criterion_ids}
        for (role, respondent, criterion_id), ranks in ranking_sets.items():
            if criterion_id not in per_criterion or len(ranks) < 2:
                continue
            if role == GRADER_ROLE:
                weight = float(scoring["grader_weight"])
            else:
                weight = reliability[respondent]
            if weight > 0:
                per_criterion[criterion_id].add_ranking(ranks, weight)
        criterion_strengths = {
            cid: bradley_terry(paper_ids, comparisons)
            for cid, comparisons in per_criterion.items()
        }
        reliability = _reviewer_reliability(
            ranking_sets, criterion_strengths, floor=float(scoring["reliability_floor"])
        )
    overall = {
        pdf_id: sum(
            weights[cid] * criterion_strengths[cid][pdf_id] for cid in criterion_ids
        )
        for pdf_id in paper_ids
    }
    compared = {
        pdf_id
        for (role, _, _), ranks in ranking_sets.items()
        if role == STUDENT_ROLE and len(ranks) >= 2
        for pdf_id in ranks
        if pdf_id in overall
    }
    reliability_by_reviewer = dict(reliability)

    scores_by_paper: dict[str, list[float]] = defaultdict(list)
    notes_by_paper: dict[str, list[str]] = defaultdict(list)
    for row in grader_scores:
        pdf_id = row.get("pdf_id", "")
        text = (row.get("score") or "").strip().rstrip("%")
        if text:
            try:
                score = float(text)
            except ValueError as exc:
                raise PeerRankError(
                    f"Grader {row.get('grader')} gave '{text}' for {pdf_id}; "
                    "fix it in grader-scores.csv."
                ) from exc
            if not 0 <= score <= 100:
                raise PeerRankError(
                    f"Grader score {score} for {pdf_id} is outside 0-100."
                )
            scores_by_paper[pdf_id].append(score)
        if (row.get("notes") or "").strip():
            notes_by_paper[pdf_id].append(row["notes"].strip())
    calibration_points = [
        (overall[pdf_id], statistics.mean(scores))
        for pdf_id, scores in sorted(scores_by_paper.items())
        if scores and pdf_id in overall and pdf_id in compared
    ]
    if len(calibration_points) < 2:
        raise PeerRankError("Need grader scores for at least two ranked papers.")
    intercept, slope = theil_sen(calibration_points)
    if slope <= 0:
        raise PeerRankError(
            "Peer rankings run opposite to the grader scores (non-positive slope); "
            "review the grader sample before finalizing."
        )

    def fitted(pdf_id: str) -> float:
        return intercept + slope * overall[pdf_id]

    grades = {pdf_id: _clamp(fitted(pdf_id)) for pdf_id in compared}
    # Papers a grader scored get that score directly.
    for pdf_id, scores in scores_by_paper.items():
        if scores and pdf_id in papers:
            grades[pdf_id] = statistics.mean(scores)

    warnings = _coverage_warnings(overall, compared, calibration_points)
    for warning in warnings:
        log.warning(warning)

    # Rank positions for author-facing per-criterion standing.
    ranked_ids = sorted(compared)
    standing: dict[str, dict[str, str]] = defaultdict(dict)
    for cid in criterion_ids:
        order = sorted(ranked_ids, key=lambda pdf_id: -criterion_strengths[cid][pdf_id])
        for position, pdf_id in enumerate(order):
            standing[pdf_id][cid] = _tercile(position / max(1, len(order)))

    grade_rows = []
    feedback_dir = work_dir / "feedback"
    feedback_dir.mkdir(exist_ok=True)
    visible_comments = [
        c for c in config.get("comments") or [] if c["visible_to_author"]
    ]
    comment_prompts = {c["id"]: c["prompt"] for c in visible_comments}
    reviews_received = defaultdict(set)
    for (role, respondent, _), ranks in ranking_sets.items():
        if role == STUDENT_ROLE:
            for pdf_id in ranks:
                reviews_received[pdf_id].add(respondent)
    for pdf_id in paper_ids:
        grade = grades.get(pdf_id)
        grade_rows.append(
            {
                "pdf_id": pdf_id,
                "submitter_id": papers[pdf_id]["submitter_id"],
                "peer_reviews": len(reviews_received[pdf_id]),
                "overall_strength": _fmt(overall[pdf_id], 3),
                **{
                    f"strength_{cid}": _fmt(criterion_strengths[cid][pdf_id], 3)
                    for cid in criterion_ids
                },
                "grader_score_mean": _fmt(
                    statistics.mean(scores_by_paper[pdf_id])
                    if scores_by_paper[pdf_id]
                    else None
                ),
                "proposed_grade_percent": _fmt(grade),
                "manual_override_percent": "",
                "status": (
                    "no_rankings"
                    if grade is None and not scores_by_paper[pdf_id]
                    else "grader_sample" if scores_by_paper[pdf_id] else "peer_ranked"
                ),
            }
        )
        lines = ["# Peer-review feedback", ""]
        if pdf_id in compared:
            lines += [
                "## Where your paper stood among the class",
                "",
                "| Criterion | Standing |",
                "| --- | --- |",
            ]
            lines += [
                f"| {criterion['prompt']} | {standing[pdf_id][criterion['id']]} |"
                for criterion in criteria
            ]
        for comment_id, prompt in comment_prompts.items():
            texts = [
                row["text"].strip()
                for row in comments
                if row["pdf_id"] == pdf_id
                and row["question_id"] == comment_id
                and row["role"] == STUDENT_ROLE
                and row["text"].strip()
            ]
            if texts:
                lines += ["", f"## {prompt}", ""] + [f"- {text}" for text in texts]
        if notes_by_paper[pdf_id]:
            lines += ["", "## Instructor feedback", ""] + notes_by_paper[pdf_id]
        (feedback_dir / f"{pdf_id}.md").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )

    participation_rows = _participation(
        reliability_by_reviewer,
        config,
        scoring,
        assignments,
        ranking_sets,
        comments,
        grades,
        criterion_strengths,
        weights,
        work_dir / "reviewer-feedback",
    )

    calibration_rows = [
        {
            "pdf_id": pdf_id,
            "overall_strength": _fmt(overall[pdf_id], 3),
            "grader_score_mean": _fmt(statistics.mean(scores)),
            "fitted_grade": _fmt(fitted(pdf_id)),
            "grader_minus_fitted": _fmt(statistics.mean(scores) - fitted(pdf_id)),
        }
        for pdf_id, scores in sorted(scores_by_paper.items())
        if scores and pdf_id in compared
    ]
    calibration_rows.append(
        {
            "pdf_id": "(fit)",
            "overall_strength": f"slope={slope:.3f}",
            "grader_score_mean": f"intercept={intercept:.3f}",
            "fitted_grade": "",
            "grader_minus_fitted": "",
        }
    )

    outputs = {
        "proposed_paper_grades": work_dir / "proposed-paper-grades.csv",
        "calibration": work_dir / "grader-calibration.csv",
        "participation": work_dir / "reviewer-participation.csv",
        "feedback": feedback_dir,
        "reviewer_feedback": work_dir / "reviewer-feedback",
    }
    _write_csv(
        outputs["proposed_paper_grades"],
        grade_rows,
        [
            "pdf_id",
            "submitter_id",
            "peer_reviews",
            "overall_strength",
            *[f"strength_{cid}" for cid in criterion_ids],
            "grader_score_mean",
            "proposed_grade_percent",
            "manual_override_percent",
            "status",
        ],
    )
    _write_csv(
        outputs["calibration"],
        calibration_rows,
        [
            "pdf_id",
            "overall_strength",
            "grader_score_mean",
            "fitted_grade",
            "grader_minus_fitted",
        ],
    )
    _write_csv(
        outputs["participation"],
        participation_rows,
        [
            "reviewer_id",
            "assigned_papers",
            "completion_percent",
            "countable_pairs",
            "misordered_pairs",
            "accuracy_penalty_percent",
            "consensus_weight",
            "proposed_participation_percent",
            "manual_override_percent",
            "flags",
            "reviewer_note",
        ],
    )
    return outputs


def _reviewer_reliability(
    ranking_sets: dict[tuple[str, str, str], dict[str, int]],
    criterion_strengths: dict[str, dict[str, float]],
    *,
    floor: float,
) -> dict[str, float]:
    """Weight = 2 * (share of pairs ordered like the consensus) - 1, floored.

    A reviewer at chance (50%) gets ``floor``; a perfect one gets 1. Ties count
    as half agreement.
    """
    agree: dict[str, float] = defaultdict(float)
    total: dict[str, int] = defaultdict(int)
    for (role, respondent, criterion_id), ranks in ranking_sets.items():
        if role != STUDENT_ROLE or criterion_id not in criterion_strengths:
            continue
        strengths = criterion_strengths[criterion_id]
        for a, b in itertools.combinations(sorted(ranks), 2):
            if strengths[a] == strengths[b]:
                continue
            total[respondent] += 1
            if ranks[a] == ranks[b]:
                agree[respondent] += 0.5
            elif (ranks[a] < ranks[b]) == (strengths[a] > strengths[b]):
                agree[respondent] += 1
    weights: dict[str, float] = defaultdict(lambda: 1.0)
    for respondent, count in total.items():
        weights[respondent] = max(floor, 2 * agree[respondent] / count - 1)
    return weights


def _coverage_warnings(
    overall: dict[str, float],
    compared: set[str],
    calibration_points: list[tuple[float, float]],
) -> list[str]:
    """Suggest extra grader papers when many papers sit outside the sample."""
    sample_low = min(x for x, _ in calibration_points)
    sample_high = max(x for x, _ in calibration_points)
    ordered = sorted(compared, key=lambda pdf_id: overall[pdf_id])
    below = [pdf_id for pdf_id in ordered if overall[pdf_id] < sample_low]
    above = [pdf_id for pdf_id in ordered if overall[pdf_id] > sample_high]
    warnings = []
    limit = max(2, len(ordered) // 6)
    if len(below) > limit:
        suggestion = below[len(below) // 2]
        warnings.append(
            f"{len(below)} papers rank below every grader-scored paper; consider "
            f"grading {suggestion} (peer-rank grader-forms --pdf-id {suggestion})."
        )
    if len(above) > limit:
        suggestion = above[len(above) // 2]
        warnings.append(
            f"{len(above)} papers rank above every grader-scored paper; consider "
            f"grading {suggestion} (peer-rank grader-forms --pdf-id {suggestion})."
        )
    return warnings


def _participation(
    reliability: dict[str, float],
    config: dict[str, Any],
    scoring: dict[str, Any],
    assignments: dict[str, dict[str, str]],
    ranking_sets: dict[tuple[str, str, str], dict[str, int]],
    comments: list[dict[str, str]],
    grades: dict[str, float],
    criterion_strengths: dict[str, dict[str, float]],
    weights: dict[str, float],
    feedback_dir: Path,
) -> list[dict[str, str]]:
    criteria = config["criteria"]
    required_comments = [
        c["id"] for c in config.get("comments") or [] if c.get("required", True)
    ]
    tolerance = float(scoring["accuracy_tolerance_points"])
    max_penalty = float(scoring["max_accuracy_penalty_percent"])
    ranking_share = float(scoring["ranking_completion_weight_percent"])
    written_share = float(scoring["written_completion_weight_percent"])
    answered_comments = {
        (row["respondent_id"], row["pdf_id"], row["question_id"])
        for row in comments
        if row["role"] == STUDENT_ROLE and row["text"].strip()
    }
    feedback_dir.mkdir(exist_ok=True)
    rows = []
    for reviewer_id in sorted(assignments, key=lambda value: (len(value), value)):
        assigned = set(assignments[reviewer_id].values())
        flags = []
        complete_grids = 0
        reviewer_ranks: dict[str, dict[str, int]] = {}
        for criterion in criteria:
            ranks = ranking_sets.get((STUDENT_ROLE, reviewer_id, criterion["id"]), {})
            ranks = {
                pdf_id: rank for pdf_id, rank in ranks.items() if pdf_id in assigned
            }
            reviewer_ranks[criterion["id"]] = ranks
            if set(ranks) == assigned:
                complete_grids += 1
            if len(set(ranks.values())) < len(ranks):
                flags.append(f"tied_ranks:{criterion['id']}")
        ranking_fraction = complete_grids / len(criteria)
        if required_comments:
            answered = sum(
                (reviewer_id, pdf_id, comment_id) in answered_comments
                for pdf_id in assigned
                for comment_id in required_comments
            )
            written_fraction = answered / (len(assigned) * len(required_comments))
        else:
            written_fraction = 1.0
        completion = (
            (ranking_share * ranking_fraction + written_share * written_fraction)
            / (ranking_share + written_share)
            * 100
        )
        if ranking_fraction == 0:
            flags.append("no_rankings")
        elif ranking_fraction < 1:
            flags.append("incomplete_rankings")
        if written_fraction < 1:
            flags.append("missing_comments")

        # Reviewer's overall order: weighted mean rank across answered criteria.
        mean_rank: dict[str, float] = {}
        for pdf_id in assigned:
            parts = [
                (weights[cid], ranks[pdf_id])
                for cid, ranks in reviewer_ranks.items()
                if pdf_id in ranks
            ]
            if parts:
                mean_rank[pdf_id] = sum(w * r for w, r in parts) / sum(
                    w for w, _ in parts
                )
        countable = 0
        misordered = 0.0
        for a, b in itertools.combinations(sorted(mean_rank), 2):
            if (
                a not in grades
                or b not in grades
                or abs(grades[a] - grades[b]) <= tolerance
            ):
                continue
            countable += 1
            better, worse = (a, b) if grades[a] > grades[b] else (b, a)
            if mean_rank[better] > mean_rank[worse]:
                misordered += 1
            elif mean_rank[better] == mean_rank[worse]:
                misordered += 0.5
        penalty = max_penalty * misordered / countable if countable else 0.0
        proposed = completion * (1 - penalty / 100)

        note = _divergence_note(config, reviewer_ranks, criterion_strengths)
        rows.append(
            {
                "reviewer_id": reviewer_id,
                "assigned_papers": str(len(assigned)),
                "completion_percent": _fmt(completion),
                "countable_pairs": str(countable),
                "misordered_pairs": _fmt(misordered, 1),
                "accuracy_penalty_percent": _fmt(penalty),
                "consensus_weight": _fmt(reliability.get(reviewer_id), 2),
                "proposed_participation_percent": _fmt(proposed),
                "manual_override_percent": "",
                "flags": ";".join(flags),
                "reviewer_note": note,
            }
        )
        lines = ["# Peer-review participation", ""]
        lines.append(f"Completion: {completion:.0f}%.")
        if countable:
            agreed = countable - misordered
            lines.append(
                f"Your overall ordering agreed with the final grades on {agreed:g} of "
                f"{countable} clearly separated pair(s) of papers."
            )
        else:
            lines.append(
                "Your papers were close enough in final grade that no ordering "
                "penalty applied."
            )
        (feedback_dir / f"{reviewer_id}.md").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )
    return rows


def _divergence_note(
    config: dict[str, Any],
    reviewer_ranks: dict[str, dict[str, int]],
    criterion_strengths: dict[str, dict[str, float]],
    *,
    minimum_gap: float = 0.5,
) -> str:
    """Name the criterion where the reviewer most often reversed the consensus."""
    worst: tuple[float, str] | None = None
    for criterion in config["criteria"]:
        cid = criterion["id"]
        ranks = reviewer_ranks.get(cid, {})
        strengths = criterion_strengths[cid]
        pairs = reversed_pairs = 0
        for a, b in itertools.combinations(sorted(ranks), 2):
            if abs(strengths[a] - strengths[b]) < minimum_gap or ranks[a] == ranks[b]:
                continue
            pairs += 1
            consensus_a_better = strengths[a] > strengths[b]
            if consensus_a_better != (ranks[a] < ranks[b]):
                reversed_pairs += 1
        if pairs and reversed_pairs / pairs >= 0.5:
            share = reversed_pairs / pairs
            if worst is None or share > worst[0]:
                worst = (share, criterion["prompt"])
    if worst is None:
        return ""
    return (
        "Your rankings differed most from the class on: "
        f"\u201c{worst[1]}\u201d. Consider weighing it a bit more carefully next time."
    )


# --------------------------------------------------------------------------- #
# Canvas
# --------------------------------------------------------------------------- #


def _effective(row: dict[str, str], proposed_key: str) -> float | None:
    text = (row.get("manual_override_percent") or "").strip() or (
        row.get(proposed_key) or ""
    ).strip()
    return float(text) if text else None


def plan_rank_push(work_dir: Path) -> dict[str, Any]:
    """Collect what a Canvas push would write, without touching Canvas."""
    grades = _read_csv(work_dir / "proposed-paper-grades.csv")
    participation = _read_csv(work_dir / "reviewer-participation.csv")
    if not grades or not participation:
        raise PeerRankError("Run `peer-rank finalize` before pushing.")
    papers = []
    for row in grades:
        score = _effective(row, "proposed_grade_percent")
        if score is None:
            log.warning(
                "Skipping %s: no grade (status %s).", row["pdf_id"], row["status"]
            )
            continue
        feedback = (work_dir / "feedback" / f"{row['pdf_id']}.md").read_text(
            encoding="utf-8"
        )
        papers.append((int(row["submitter_id"]), score, feedback))
    reviewers = []
    for row in participation:
        score = _effective(row, "proposed_participation_percent")
        path = work_dir / "reviewer-feedback" / f"{row['reviewer_id']}.md"
        feedback = path.read_text(encoding="utf-8") if path.is_file() else ""
        # The note lives only in the CSV so instructor edits there take effect.
        if (row.get("reviewer_note") or "").strip():
            feedback += "\n" + row["reviewer_note"].strip() + "\n"
        reviewers.append((int(row["reviewer_id"]), score or 0.0, feedback))
    return {"papers": papers, "reviewers": reviewers}


def create_review_assignment(
    canvas_course: Any,
    work_dir: Path,
    *,
    due_at: str | None,
    lock_at: str | None,
    published: bool,
) -> int:
    """Create the Canvas assignment students submit their screenshot to."""
    config = load_workspace(work_dir)
    existing = (config.get("canvas") or {}).get("review_assignment_id")
    if existing:
        raise PeerRankError(
            f"Workspace already has review assignment {existing}; remove it from "
            f"{WORKSPACE_FILE} to create another."
        )
    description = (
        f"<p>{config.get('instructions') or ''}</p>"
        "<p>Your personal review form link is in the comments on this assignment "
        "(open <em>Submission details</em> or the feedback panel). Fill out the form, "
        "then submit a screenshot of the Google Forms confirmation page here.</p>"
        "<p>Your grade depends on completing the form and on ranking papers "
        "thoughtfully; papers that are close in quality are never held against you.</p>"
    )
    assignment = canvas_course.course.create_assignment(
        assignment={
            "name": f"{config['name']} (peer ranking)",
            "description": description,
            "submission_types": ["online_upload"],
            "allowed_extensions": ["png", "jpg", "jpeg", "pdf", "heic", "webp"],
            "points_possible": (config.get("canvas") or {}).get("points_possible", 10),
            "grading_type": "points",
            "due_at": due_at,
            "lock_at": lock_at,
            "published": published,
        }
    )
    config.setdefault("canvas", {})["review_assignment_id"] = int(assignment.id)
    save_workspace(work_dir, config)
    return int(assignment.id)


def plan_link_comments(
    work_dir: Path, links: dict[str, dict[str, str]]
) -> list[tuple[int, str]]:
    config = load_workspace(work_dir)
    planned = []
    for entry in links.values():
        if entry["role"] != STUDENT_ROLE:
            continue
        planned.append(
            (
                int(entry["respondent_id"]),
                f"Your {config['name']} review form: {entry['responder_uri']}\n"
                "Submit a screenshot of the confirmation page once you are done.",
            )
        )
    return sorted(planned)


def post_link_comments(
    canvas_course: Any, work_dir: Path, planned: list[tuple[int, str]]
) -> int:
    config = load_workspace(work_dir)
    assignment_id = (config.get("canvas") or {}).get("review_assignment_id")
    if not assignment_id:
        raise PeerRankError("Create the review assignment first (`peer-rank assign`).")
    assignment = canvas_course.course.get_assignment(int(assignment_id))
    submissions = {int(s.user_id): s for s in assignment.get_submissions()}
    written = 0
    for user_id, text in planned:
        submission = submissions.get(user_id)
        if submission is None:
            log.warning("No submission record for user %s; skipping link.", user_id)
            continue
        submission.edit(comment={"text_comment": text})
        written += 1
    return written


def push_rank_grades(
    canvas_course: Any,
    work_dir: Path,
    plan: dict[str, Any],
    *,
    include_comments: bool = True,
) -> int:
    config = load_workspace(work_dir)
    review_assignment_id = (config.get("canvas") or {}).get("review_assignment_id")
    if not review_assignment_id:
        raise PeerRankError("Workspace has no review_assignment_id to grade.")
    written = 0
    for assignment_id, entries in (
        (config["source_assignment_id"], plan["papers"]),
        (review_assignment_id, plan["reviewers"]),
    ):
        assignment = canvas_course.course.get_assignment(int(assignment_id))
        submissions = {int(s.user_id): s for s in assignment.get_submissions()}
        for user_id, score, feedback in entries:
            submission = submissions.get(user_id)
            if submission is None:
                raise PeerRankError(
                    f"Assignment {assignment_id} has no submission record "
                    f"for user {user_id}."
                )
            kwargs: dict[str, Any] = {"submission": {"posted_grade": f"{score:g}%"}}
            if include_comments and feedback.strip():
                kwargs["comment"] = {"text_comment": feedback}
            submission.edit(**kwargs)
            written += 1
    return written

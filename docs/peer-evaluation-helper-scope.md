# Peer evaluation helper proposal

Status: implemented as `peer-eval`; see README for usage and operational details.
Based on local `grading/peer-eval/peerevaluation.py` and LMSInterface code;
the live Google spreadsheet has not been inspected. The first release supports
named CSV layouts, validates ratings on a 1–5 scale, and permits lower grades only
after the displayed replacement plan is confirmed. No-peer-review students are
flagged without grade updates. Reviewer comments are not published. This document
records the design; uncertain writes currently require manual reconciliation of
the per-student publishing journal rather than automatic comment-ID reconciliation.

## Proposed interface

Add `peer-eval` to `lms-interface-helper`, distinct from the existing Canvas
`peer-review` survey workflow. The default operation downloads, analyzes, and
writes a local preview. Canvas writes require an explicit push request and
interactive confirmation after displaying the destination and changes.

```bash
lms-interface-helper peer-eval --course-id 123 --assignment-id 456 \
  --class-name 'CST334 (online)' --weeks-back 3 \
  --names-file names.yaml --work-dir ./peer-eval-pa3
```

Optional `--sheet-url` defaults to
`https://docs.google.com/spreadsheets/d/1lHFCd9VKClL-3mrcDhBoYZdsx0tyINQvxfWfa8iH-94/edit?gid=1463460555#gid=1463460555`.
Honor the selected `gid`, rather than silently reading the first worksheet.
Allow `--input-csv` as an alternative for offline use and reproducible debugging.
Read the maximum points from the destination Canvas assignment.

Offer `--project-name` to select the form's project/assignment field. This is
different from the destination Canvas assignment ID. List available classes and
projects when selectors are missing or ambiguous; never merge multiple project
groups into one grade accidentally.

## Processing and review

1. Fetch the destination assignment and current Canvas student roster, explicitly
   requesting names for this local matching operation. Use Canvas IDs throughout
   aggregation and publishing.
2. Download a fresh response snapshot using authenticated Google access. Reuse
   existing OAuth conventions, but use Sheets read access appropriate for an
   existing spreadsheet; the current Forms workflow's scopes are not a drop-in
   solution. Do not require public sharing of student data.
3. Validate headers, timestamps, and rating fields. Support the current form's
   named column variants and repeated teammate columns. Report malformed rows
   with row numbers; block publishing until unresolved grading errors are fixed.
4. Filter by class, project, and submission timestamp. Show row counts before
   and after filtering. Zero matching rows must never produce missing-submission
   penalties for the entire roster.
5. Resolve respondent and teammate identities against the roster and approved
   aliases. Deduplicate only after identity resolution: retain the latest response
   per Canvas student and selected evaluation period/project. Conflicting ties
   require review. This avoids counting resubmissions under spelling variants.
   The retained response replaces the respondent's entire earlier response,
   including teammate ratings. Independent respondents' reviews of the same
   teammate remain separate and all contribute to that teammate's average.
6. Aggregate received peer ratings; record respondent submission status separately.
   Include every roster student in the preview, including students with no data.
7. Write a score table and local structured plan with input snapshot fingerprint,
   filters, mappings, destination, scoring version, proposed grades/comments, and
   excluded or unresolved rows. Preserve the snapshot for review and replay.
8. On `--push`, show exact changes and require confirmation. Publish only a resolved
   plan; do not silently refresh source data after it has been reviewed. Recheck
   destination and current grades, and require review if they changed.

Local snapshots, name mappings, and reports contain student information. Store
them outside tracked example files; fixtures and documentation use synthetic data.

## Name mapping

Auto-accept only unique exact roster-name matches and explicit aliases. Case and
whitespace normalization can be automatic when unique; accent removal, token
reordering, and fuzzy matching should generate suggestions. Duplicate display
names always require an explicit Canvas ID.

Continue accepting the legacy `Canonical Name: [aliases]` YAML format when the
canonical name resolves uniquely. Prefer a new stable-ID format for saved maps:

```yaml
students:
  "1001":
    name: Example Student
    aliases: [Example S.]
```

Write an editable `names.yaml` keyed by canonical roster names. Each value is a
dictionary of observed spellings and occurrence counts. Put unresolved spellings
under `UNKNOWN` at the bottom. The instructor moves those entries under the
correct student and supplies this file as `--names-file` on the next run. Preserve
approved aliases even if absent from the current responses. Append Canvas IDs to
keys for duplicate roster names. Keep candidate details in the structured plan
for diagnostics. Never treat an unedited fuzzy suggestion as approval. Block push
while relevant identities remain unresolved, since even an unresolved respondent
can otherwise cause an incorrect missing-submission penalty.

## Scoring compatibility

Preserve `convert_to_points` from the old script exactly:

- Average numeric peer ratings only; self ratings do not contribute.
- Peer average <= 1: zero points.
- Peer average >= 3: full assignment points.
- Otherwise: `peer_average / 3 * points_possible`.
- If the student did not submit an evaluation, halve that calculated score.
- No usable peer ratings: no calculated grade; flag for instructor review.

The instructor confirmed the sharp drop near 1 and full credit at 3 are intentional.
Validate finite ratings against the actual form's
scale once confirmed, rather than treating invalid values as valid reviews.

For a calculated grade with a missing submission, propose this comment:
"You are receiving half credit because you have not submitted your peer
evaluation. Please email me ASAP."
Do not infer a half-maximum grade when no peer ratings exist. Display the exact
numeric result, including zero, alongside the proposed comment for review.

The existing `push_feedback` defaults to keeping the previous higher grade and
uploads feedback text as an attachment. Publishing must deliberately choose grade
replacement behavior and add a native Canvas text comment if that is the intended
student experience. Never delete existing comments. Record per-student outcomes
and comment IDs so retries resume partial failures without duplicating comments;
an interrupted request with an uncertain outcome needs reconciliation first.

## Date and class recommendation

Require an explicit class selector initially; Canvas course names and form labels
need not agree. Save the selected label in the workspace for reuse.

Default to `--weeks-back 3`, accepting a positive number of weeks. At acquisition,
capture the current time and accept timestamps from that time minus three weeks
through that time, inclusive. Display and persist these absolute bounds and the
timezone (from the spreadsheet when available); reviewing or retrying an existing
plan uses its saved snapshot and bounds. A fresh acquisition creates a new window.
This requires no manual date entry for normal use. Keep explicit start/end dates
as an optional alternative, mutually exclusive with an explicit `--weeks-back`.
Interpret those as inclusive local calendar dates.

Require the form's class label even when recent responses include several classes,
such as `CST334 (online)` and `CST463`. Do not automatically select a label based
on the Canvas course name in the first release. First-run discovery should show
available class/project labels, counts, and timestamp ranges. Do not silently
derive bounds from Canvas due dates. Multiple projects within the selected window
still require an explicit project selection before publishing.

## Implementation slices and acceptance checks

1. Extract parsing, identity resolution, and scoring into `peer_evaluation.py`;
   add synthetic regression tests for scoring boundaries, missing self/peer data,
   duplicate responses, ambiguous names, and invalid ratings/timestamps.
2. Add a Sheets response reader and helper CLI wiring. Test worksheet selection,
   authentication failures, schema variants, class/project filtering, and timezone
   boundaries with mocked services. Keep pandas/fuzzywuzzy optional or avoid them;
   this workflow can use existing dependencies and standard-library matching.
3. Add preview artifacts and reviewed mapping import. Test that unresolved names,
   empty selections, and multiple project groups block publishing.
4. Add confirmed Canvas publishing with mocked tests for exact grades/comments,
   existing-grade changes, cancellation, partial failure, and retry behavior.

Open policy choices before implementation: whether to support both legacy CSV
layouts in the first release; whether
lowering an existing grade should be allowed after explicit review; and whether
individual reviewer comments should ever be sent to students (proposed default:
do not publish them).

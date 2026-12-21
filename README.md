# LMSInterface

Lightweight LMS abstraction focused on Canvas. This repo is primarily used
as a vendored dependency in teaching tools.

## Usage

Set Canvas credentials in `~/.env` (or pass `env_path` to `CanvasInterface`):

- `CANVAS_API_URL`
- `CANVAS_API_KEY`

For production, use:

- `CANVAS_API_URL_prod`
- `CANVAS_API_KEY_prod`

## Tests

Run:

```bash
pytest
```

Tests live in `lms_interface/tests/` so they vendor cleanly.

## Helper Commands

`lms-interface-helper` groups commands by task. Every command has `--help`.

| Group | Action | Writes to Canvas? |
|---|---|---|
| `course` | `plan` — build calendar files; optionally publish schedule/modules/quizzes | with `--apply` |
| | `delete-empty-folders` | with `--apply` |
| `cleanup` | `missing` — set late-policy status from due dates | with `--apply` |
| | `deprecate` — rename "(deprecated)" and close an assignment | with `--apply` |
| `download` | `submissions` — latest submission attachments | no |
| | `feedback` — comments + comment attachments → `feedback.csv` | no |
| `quiz` | `results` — student-analysis CSV | no |
| | `check` — find near-miss answers; `--apply` raises those scores | with `--apply` |
| | `grade` — interactive per-question hand grading | yes (as you grade) |
| `peer-review` | `create`, `export`, `start`, `finalize`, `push` | `create`/`push` with `--apply` |
| `peer-eval` | `preview`, `push` | `push` with `--apply` |

Conventions shared by every command:

- `--course-id` and `--prod` pick the Canvas destination each run (default: dev).
  Workspaces never record dev vs. prod, so a run rehearsed on dev can be repeated
  against production by adding `--prod`.
- Commands that write to Canvas only preview unless given `--apply`, which then
  asks for confirmation; `--yes` skips the prompt.
- `--output` is a single file, `--output-dir` a directory of generated files, and
  `--work-dir` a stateful workspace reused across steps.
- Quiz commands accept either `--quiz-id` or the backing `--assignment-id`.

The pre-0.12 command names (`cleanup-missing`, `peer-review-setup`, …) still work
for one release, printing their replacement. `closed`, `unsubmitted`, `missing`,
and `ungraded` were removed; use `cleanup missing`.

## Cleanup Missing Helper

Use `cleanup missing` to normalize Canvas late-policy status for unsubmitted work:

- Past due: set to `missing`
- Future due: set to `none`

The helper can also clear stale placeholder grades (`Incomplete`/`0`) on future-due,
contentless placeholder submissions.

When run in an interactive terminal, the helper now shows a live progress view
with the current assignment and a running results table. Use `--plain-output` if
you want the older plain text behavior.

Preview, then apply:

```bash
lms-interface-helper cleanup missing --course-id <COURSE_ID>
lms-interface-helper cleanup missing --course-id <COURSE_ID> --apply
```

Each assignment's submissions are fetched with one paginated request, rather
than one request per student.

Useful flags:

- `--assignment-id <ID>`: scope to one assignment
- `--clear-placeholder-grades`: clear stale placeholder grades
- `--limit N`: only the first N students (trial runs)
- `--include-unpublished`: include unpublished assignments
- `--debug`: verbose per-student logs

Recommended rollout:

1. Preview one assignment (`--assignment-id`).
2. Add `--apply` for that assignment and verify in the Canvas UI.
3. Preview course-wide.
4. Run course-wide with `--apply`.

## Manual Grade Test Harness

Use `test.py` for one-off grading against a real Canvas submission while you
are validating rubric behavior or feedback formatting.

Example:

```bash
python test.py grade \
  --course-id <COURSE_ID> \
  --assignment-id <ASSIGNMENT_ID> \
  --student-id <STUDENT_ID> \
  --score 8 \
  --comments "Well done." \
  --rubric-assessment '{"criterion 1": 5, "crit2": {"points": 3, "rating_id": "rat3"}}'
```

Useful notes:

- `--rubric-assessment` accepts either inline JSON/YAML or a path to a file
  containing an object.
- Rubric keys should be the exact criterion names shown in Canvas, such as
  `criterion 1` and `crit2` in the example above.
- If you omit `--score`, the Canvas wrapper derives the posted grade from the
  rubric points total.
- This command posts feedback to an existing assignment. It does not create or
  attach rubrics to assignments.

## Course Plan Helper

Generate a student-facing calendar (HTML + JSON) from a course plan YAML and
optionally publish it to Canvas as a page.

Dry-run / local generation only:

```bash
lms-interface-helper course plan --plan course_plans/cst334_compact.yaml --output-dir build/cst334
```

Preview Canvas publishing (adding `--course-id` enables it), then publish:

```bash
lms-interface-helper course plan --plan course_plans/cst334_compact.yaml --course-id <COURSE_ID>
lms-interface-helper course plan --plan course_plans/cst334_compact.yaml --course-id <COURSE_ID> --apply
```

Useful flags:

- `--page-title`: override published page title
- `--module-name`: module to place schedule page link in (default: `Course Schedule`)
- `--weekly-slides`: create/reuse `Week XX` modules and add slide URL links
- `--attendance`: create/update attendance check-in quizzes
- `--assignments`: create/update generated assignments
- `--weekly-module-template`: override week module naming (default from plan: `Week {week_number}`)

Plan hint:

- Set `sync.topics_per_meeting: 2` (or higher) when a single class session covers multiple topic blocks.
- Set `duration_hours` on a topic when it needs extra in-class time (for example `duration_hours: 3`).
- Use reusable placeholders to insert spacer blocks without redefining `tbd-*` topics each term.
- Define `resource_defaults.lecture_slides_base_url` to avoid repeating full slide URLs in each topic.

Example:

```yaml
resource_defaults:
  lecture_slides_base_url: https://github.com/CSUMB-SCD-instructors/CST334/tree/main/slides/pdfs

topics:
  - id: process-scheduling-os7
    lecture_slides:
      - OSTEP 07.pdf
```

Reusable placeholder example:

```yaml
placeholders:
  tbd:
    title: Buffer / TBD
    new_material: false

topics:
  - id: mlfq
    duration_hours: 3
  - placeholder: tbd
    duration_hours: 1
```

Validate a plan file against the schema:

```bash
python scripts/validate_course_plan.py course_plans/cst334_compact.yaml
```

## Parallel Uploads

Question uploads support multi-threading to speed up large quizzes. The default
behavior uses a small worker pool and limits in-flight requests.

Defaults:

- `max_workers = 4`
- `max_in_flight = 8`

If any worker receives a Canvas `429`, all workers respect a shared backoff
window before continuing.

You can override these via `CanvasCourse.create_question(...)` or by calling
the lower-level `_upload_question_payloads(...)`.

## Backend Abstraction (LTI-Ready)

New tools should depend on the LMS-agnostic interfaces and adapters instead
of Canvas directly. This makes it easier to add an LTI backend later.

Recommended entry points:

- `CanvasBackend` for the current Canvas API
- `PrivacyBackend` to enforce FERPA-friendly anonymization
- `CanvasInterface(privacy_mode="id_only")` for quick ID-only redaction

By default, student names are redacted. To request real names, pass
`include_names=True` to:

- `CanvasCourse.get_students(...)`
- `CanvasAssignment.get_submissions(...)`
- `CanvasQuiz.get_quiz_submissions(...)`

Example:

```python
from lms_interface.backends import CanvasBackend
from lms_interface.privacy import PrivacyBackend

backend = CanvasBackend(prod=False)
backend = PrivacyBackend(backend, salt="my-course-salt", mode="pseudonymous")

course = backend.get_course(12345)
students = course.get_students()
```

Privacy modes:

- `pseudonymous`: hashed IDs (requires `LMS_PRIVACY_SALT`)
- `id_only`: uses the real Canvas ID but redacts names (`Student <id>`)

## Vendoring

Use the shared script to vendor into another project:

```bash
python scripts/vendor_into_project.py /path/to/target --top-level
```

## GitHub Release Artifacts

This repo can publish wheel/sdist artifacts to GitHub Releases on tag pushes.

Flow:

1. Bump version and publish commit/tag in one step (for example via `git bump patch`).
2. GitHub Actions builds `dist/*` and attaches artifacts to that release.

Default one-command option:

```bash
git bump patch
```

Optional local-only bump (no push/tag):

```bash
git bump patch --no-tag --no-push
```

Tag/version contract:

- Tag `vX.Y.Z` must match `project.version = "X.Y.Z"` in `pyproject.toml`.
- The release workflow fails if they do not match.

Downstream projects can pin to a release artifact instead of vendoring:

```toml
dependencies = [
  "lms-interface @ https://github.com/<org>/LMSInterface/releases/download/v0.4.5/lms_interface-0.4.5-py3-none-any.whl",
]
```

## Peer-Review Surveys

Create one restricted Canvas graded survey per PDF, with a shared YAML rubric and
randomized student assignments:

```bash
lms-interface-helper peer-review create --course-id <COURSE_ID> \
  --rubric example_files/peer-review-questions.yaml
```

Add `--apply` to create the surveys. The beta deliberately creates a new
batch on every live run. The YAML requires `unlock_at`, `due_at`, and `lock_at`;
`points_possible` defaults to 1, `published` defaults to `false`, and
`reviews_per_student` is a per-reviewer cap (default 3). Each PDF receives at least
three reviews by default, and every eligible reviewer receives at least one distinct
PDF when possible. Configure `min_reviews_per_submission` and
`min_reviews_per_student` to override those minimums.

For submitted reports, use the source assignment instead of the `pdfs` list:

```bash
lms-interface-helper peer-review create --course-id <COURSE_ID> \
  --source-assignment-id <ASSIGNMENT_ID> --rubric peer-review.yaml
```

The helper takes the first PDF attachment from each source submission and never
assigns a student their own submission. Local `pdfs` remain available for debug
runs. Use `--seed` to reproduce a randomized allocation.

Peer-review YAML ignores legacy section `note` fields. Use `instructions` on the
rubric (shown above the PDF) or on a section (shown under that section heading)
for student-facing guidance.

### Export peer-review results

Export one CSV row per peer-review survey response by giving any
assignment ID from the peer-review batch. The helper derives its assignment
group, so instructors do not need to find a Canvas assignment-group ID:

```bash
lms-interface-helper peer-review export --course-id <COURSE_ID> \
  --quiz-id <PEER_REVIEW_QUIZ_ID> \
  --source-assignment-id <ORIGINAL_PDF_ASSIGNMENT_ID> \
  --rubric peer-review.yaml \
  --output peer-review-results.csv
```

The CSV includes the PDF ID embedded in each generated quiz title, the reviewer
and source-submitter IDs, submission metadata, and one column per rubric
question. `--source-assignment-id` is optional, but it resolves each PDF ID back
to its original submitter. `--assignment-id` also works when you have the
backing Canvas assignment ID; for convenience it falls back to treating an
unknown assignment ID as a Classic Quiz ID. You can instead select a batch with
`--assignment-group-name`; if multiple groups match, the helper prints every
matching group and assignment so the next run can use an unambiguous assignment
ID or `--assignment-group-id`. Supply the same peer-review YAML with
`--rubric` to give the result columns their stable rubric question IDs instead
of Canvas's localized question labels.

### Calibrated grading workspace

Grading a peer-review batch runs through a workspace directory:

```bash
# 1. Export responses, sample PDFs for instructor calibration, write professor-review.csv.
#    Add --google-forms (with --google-client-secret) to score the sample in Google Forms.
lms-interface-helper peer-review start --course-id <COURSE_ID> --quiz-id <QUIZ_ID> \
  --source-assignment-id <PDF_ASSIGNMENT_ID> --rubric peer-review.yaml --work-dir ./pr-pa3

# 2. Import any Google Forms responses, then compute grades/feedback locally.
lms-interface-helper peer-review finalize --work-dir ./pr-pa3

# 3. Preview, then write paper grades + feedback and participation grades.
lms-interface-helper peer-review push --course-id <COURSE_ID> --work-dir ./pr-pa3
lms-interface-helper peer-review push --course-id <COURSE_ID> --work-dir ./pr-pa3 --apply
```

`start --google-forms` reuses an existing workspace, so forms can be added later.
The Google credential paths are remembered in the workspace, so `finalize` needs
no Google flags. Set `canvas_push.peer_review_participation_assignment_id` in
`peer-review-workspace.yaml` (or pass `--participation-assignment-id` to `push`).
Use `push --grades-only` to fix grades without re-posting feedback comments. To
rehearse on dev and then go to production, run `push` again with `--prod` and the
production `--course-id`; the workspace does not record the environment.

## Peer evaluation grades from Google Sheets

`peer-eval` imports team evaluations, matches names to the Canvas roster, and
previews grades for an existing assignment. The default source is the configured
General Peer Review response spreadsheet, worksheet `1463460555`. It reads the
last **three weeks** and requires the form's class label:

```bash
lms-interface-helper peer-eval preview --course-id 123 --assignment-id 456 \
  --class-name 'CST334 (online)' --work-dir ./peer-eval-pa3 \
  --google-client-secret /path/to/google-oauth-client.json
```

Use a Google OAuth desktop client with the Sheets API enabled. First use prints
an authorization URL; authorize with an account that can read the spreadsheet.
The helper requests read-only Sheets access and saves a separate token at
`~/.tokens/lms-peer-eval-sheets.json`. Override with `--google-token-path`.
The workspace remembers the client JSON and token paths after a preview is saved;
subsequent runs with the same `--work-dir` can omit both flags. Explicit flags
override saved paths. For a workspace created before this feature, pass both
paths once more to save them. Only file paths are stored, not credential contents.
See the [Sheets API authorization scopes](https://developers.google.com/workspace/sheets/api/reference/rest/v4/spreadsheets/get#authorization-scopes).

Options:

- `--sheet-url URL`: select another spreadsheet and worksheet (include `gid`).
- `--input-csv responses.csv`: read a downloaded CSV instead of Google Sheets.
- `--weeks-back 2`: change the rolling window (default 3).
- `--start-date YYYY-MM-DD --end-date YYYY-MM-DD`: optional inclusive date range,
  instead of `--weeks-back`.
- `--timezone America/Los_Angeles`: override the spreadsheet timezone. CSV imports
  default to America/Los_Angeles.
- `--project-name PA3`: select a project when the window includes multiple projects.
- `--names-file names.yaml`: import approved aliases or reviewed suggestions.
- `--prod`: use production Canvas credentials.

The preview writes `scores.csv`, `plan.json`, the response snapshot, and
`names.yaml` inside the workspace. These contain student information;
workspaces include a `.gitignore` excluding their contents. No Canvas changes
occur during preview creation.
The terminal preview uses a Rich table with student names, proposed and current
grades, review counts, peer averages, submission status, and grading notes.
Teammate comments appear as bullets in a column capped at 40 characters wide,
wrapping as needed. They are saved in the local preview and CSV, not sent to Canvas.
Missing peer reviews and half-credit penalties are highlighted; the full
missing-evaluation comment is shown once below the table.

Unique roster names match automatically, ignoring case and whitespace. The generated
`names.yaml` lists every Canvas roster name, with a dictionary of observed spellings
underneath. Numbers are occurrence counts for reference; matching ignores them.
Unresolved names appear in `UNKNOWN` at the bottom:

```yaml
Example Student:
  Example Student: 2
Another Student: {}
UNKNOWN:
  Example S.: 1
```

Move `Example S.: 1` from `UNKNOWN` under `Example Student`, then rerun with
`--names-file ./peer-eval-pa3/names.yaml`. Leave `UNKNOWN: {}` when it is empty.
Only the names you assign become approved aliases. The helper preserves approved
spellings even when they are absent from the current responses. Students with
identical roster names have Canvas IDs appended to their keys to distinguish them.
Legacy `Canonical Name: [aliases]`, stable-ID `students` mappings, and the previous
suggestion-file format remain accepted as inputs.

If a teammate field contains several names separated by commas or `and`, the
helper proposes a group in the same file, above `UNKNOWN`:

```yaml
MULTIPLE_NAMES:
  "Bob Example, Casey Example":
    approved: false
    students:
      - Bob Example
      - Casey Example
UNKNOWN: {}
```

Review and correct the proposed canonical roster names, then set `approved: true`
and rerun with this file as `--names-file`. Do not copy the names to other entries.
Each listed student receives one review with the original rating; the respondent
still has only one submission. Proposed matches can be wrong, including when a
comma means "Last, First", so splitting always requires approval. A unique exact
roster name containing a comma is still matched as an individual. For ambiguous
roster names use the displayed `Name [Canvas ID: 123]` label in `students`.

To discard just that teammate entry, set `action: ignore` and `approved: true`
on the group. Other usable ratings and the respondent's submission credit remain.
Unapproved groups, invalid targets, self reviews, or overlapping individual/group
reviews block publishing. The preview shows which groups are split, ignored, or
awaiting approval. Group decisions are preserved when regenerating `names.yaml`.

The latest complete response per resolved student/project replaces earlier
responses. All independent reviewers' ratings count. Grades use the original
formula: averages at or above 3 earn full points, at or below 1 earn zero, and
other averages earn `average / 3 * assignment maximum`. Missing an evaluation
halves the earned score and adds the email-ASAP comment. Students with no peer
reviews are flagged and receive no grade update. Self ratings and individual
reviewer comments are not published. Ratings must be finite numbers from 1 to 5.
The current named form layouts and repeated teammate columns are supported;
the old positional `--old-online` CSV layout is not supported.

After reviewing the preview, publish that saved plan:

```bash
lms-interface-helper peer-eval push --course-id 123 --assignment-id 456 \
  --work-dir ./peer-eval-pa3 --apply
```

The helper rechecks the roster, assignment points, and existing grades, displays
changes, and asks for confirmation (`y`, `yes`, or `push`, ignoring capitalization;
Enter cancels). This explicitly replaces grades, including
lowering a previous grade. Missing-evaluation comments are native Canvas text
comments; existing comments remain. The implementation uses the
[Canvas submission update API](https://developerdocs.instructure.com/services/canvas/resources/submissions).

If you run `push --prod` on a workspace previewed against DEV, the helper
rebuilds the plan using the saved response snapshot, time window, and edited
`names.yaml`, checking all names against the production roster. It uses production
student IDs, assignment points, and current grades and shows the updated preview
before confirmation. You do not need a new workspace or to redo valid name matches.
The workspace's `names.yaml` is reused automatically when `--names-file` is omitted.
Unknown or ambiguous names still need review. Destination-specific plans and upload
journals keep DEV completions from skipping production uploads; switching back to
a destination with upload history resumes its saved plan for the same responses.

Unresolved names, invalid data, empty selections, and mixed projects block
publishing. The push command uses the saved snapshot rather than downloading
fresh responses. After publishing begins, use a new workspace for a fresh preview.
Retry `push --apply` in the same workspace to skip successfully completed students. If
an API write fails with an uncertain outcome, publishing stops: inspect Canvas
before retrying. In the destination's `publish-state-<id>.json`, mark that student's entry `done` if the
intended grade and comment were applied, or remove the entry only after verifying
that neither was applied. A changed existing grade requires a fresh preview.
Run only one command at a time against a workspace.

# Canvas Grade Tracker

I wanted one fast, private page where I could see all my Canvas grades, upcoming deadlines, and overall credit-weighted standing without clicking through seven separate course shells or recalculating percentages by hand every time a score drops—especially in classes where the syllabus uses weighted categories that were never configured in Canvas.

This is a zero-dependency Python script (tested on `3.13` in CI; uses no `3.13`-only syntax and is compatible with Python `3.10+`) that pulls your active courses, assignment groups, drop rules, and submissions from the Canvas REST API, applies your grading scale and custom weight overrides from `weights.json`, and compiles everything into a single static dashboard (`docs/index.html`) with live client-side **What-If** simulation.

<img src="assets/figure1.png" alt="Canvas Grade Tracker dashboard showing GPA masthead, course standing tracks, an expanded course with a dropped lab and active What-If input, and the Due next sidebar" width="1274" height="1092" />

## Features

- **Standard library only.** No `pip install`: it uses Python's built-in `urllib`, `json`, `re`, `pathlib`, `datetime`, `email.utils`, `http.client`, `math`, `os`, `sys`, `tempfile`, and `time` modules. Tested on Python `3.13` in CI (compatible with Python `3.10+`; no `3.13`-only syntax).
- **Cross-course GPA/QPA aggregation.** Weights each academic course by its credit units against a configurable grade scale (`weights.json`, sorted descending automatically by `template.html`) to show your overall average alongside individual course letter grades, numeric equivalents, percentages, and exact margins to the next grade bracket.
- **Full Canvas group and drop-rule math.** Supports weighted assignment groups, unweighted total points, `drop_lowest`, `drop_highest`, and `never_drop` protection rules—verified against Canvas's reported `computed_current_score` during builds (skipped when `use_custom_weights` is `true` or `hide_final_grades` is enabled on the course), with `earned/possible` group subtotals, natural assignment sorting (`FA1, FA2, FA10`), inline `missing`/`late`/`overdue`/`submitted` tags, and Canvas drift notices inside course rows.
- **Syllabus weight overrides and prefix bucketing.** Enabling `use_custom_weights: true` always overrides Canvas group weights with your `group_weights` map (whether Canvas leaves them at `0%` or not)—and, when `group_weights` defines keys starting with `Formative` / `Summative`, automatically buckets assignments prefixed with `FA#` / `Formative` and `SA#` / `Summative` into separate virtual weighted groups (with `drop_lowest`, `drop_highest`, and `never_drop` reset to zero/empty on those synthesized virtual groups).
- **Client-side What-If simulator.** Enter hypothetical scores directly on any graded or ungraded item to recalculate group subtotals, course percentages, letter tiers, and overall GPA/QPA in real time. Typed What-If inputs are clamped to `[0, points_possible]` (while extra-credit scores above `100%` are supported when coming from Canvas). Pass/fail what-ifs do not tint the GPA figure or show a GPA delta, and edits persist in `localStorage` across refreshes and can be cleared in one click.
- **Clutter filtering and semester grouping.** Hides pass/fail or manually hidden shells behind a toggle, groups courses by exact trimmed `term.name` (falling back to `"Other"` when blank), sorts semesters chronologically by earliest `term_start` descending with an `"All terms"` dropdown when multiple terms exist, and aggregates overdue items (`missing` or past due within the last 14 days) along with upcoming 14-day deadlines across visible courses.
- **Fault-tolerant, hardened API client.** Handles quote-aware RFC 8288 `Link`-header pagination with loop detection and same-origin HTTPS enforcement, blocks non-HTTPS redirects and strips `Authorization` across origins via `_SafeRedirectHandler`, paces leaky-bucket rate limits via `X-Rate-Limit-Remaining`, retries HTTP `429`, `502`/`503`/`504`, and throttled `403` responses with `Retry-After` and exponential backoff, validates configuration schemas before fetching, redacts tokens from error logs, and safely escapes embedded JSON payloads and external links against HTML injection.
- **Token expiry reminders.** Optionally tracks `CANVAS_TOKEN_EXPIRES` (`YYYY-MM-DD`) and displays a warning banner starting 14 days before your personal access token expires.

## How it works

1. `build_grades.py` loads environment variables (from `.env` if present or the process environment) and validates `weights.json`—automatically bootstrapping `weights.json` from `weights.example.json` on a fresh clone.
2. Active enrollments are fetched from `/api/v1/courses`, skipping deleted or completed shells, followed by paginated requests for each course's `/assignment_groups` and `/students/submissions`.
3. Any newly discovered course is added to `weights.json` with default settings (pass/fail auto-hiding only triggers when a course has at least one published, non-omitted assignment with a `grading_type` and *all* such assignments are `pass_fail` or `not_graded`; empty shells default to academic and visible with `units: 3.0`, and each assignment group's Canvas ID and weight are copied so you can customize units or syllabus overrides afterward).
4. Assignment records are filtered to exclude unpublished items, `not_graded` items, items omitted from the final grade, zero-point placeholders, and excused submissions, then mapped against custom weights and virtual `FA`/`SA` groups where configured.
5. The payload is serialized with HTML-safe character escaping and injected into `template.html` to produce a single self-contained `docs/index.html` file with zero external CSS or JavaScript dependencies.

## Run locally

1. Copy `.env.example` to `.env` and fill in your Canvas URL and personal access token:

   ```bash
   cp .env.example .env
   ```

2. Run the builder:

   ```bash
   python build_grades.py
   ```

3. Run the unit tests (includes Python/Node.js grade-engine parity checks when Node is installed):

   ```bash
   python -m unittest -v test_grades.py
   ```

4. Open `docs/index.html` in a browser.

## Customize

Grading thresholds and per-course overrides live in `weights.json` (initialized from `weights.example.json` on first run):

| Setting | What it controls |
|---|---|
| `scale_label` | Display label for your overall average (`"GPA"`, `"QPA"`, etc.) |
| `scale` | List of `{ "minimum", "letter", "qpa" }` grade cutoffs (`load_weights()` does not require descending order; `template.html` sorts it descending automatically) |
| `name` | Course display label written by `weights.example.json` and `ensure_course_entries()` for readability |
| `category` | `"academic"` or `"non_academic"` (written by `weights.example.json` and `ensure_course_entries()`; `build_grades.py` checks `category == "non_academic"` when backfilling missing `units` to `0.0` or `include_in_gpa` to `false`) |
| `units` | Credit weight of the course in the overall GPA/QPA calculation |
| `include_in_gpa` | Whether the course counts toward your overall average (set `false` for pass/fail or non-credit shells) |
| `hidden` | Whether the course starts collapsed behind the **Show non-academic** toggle |
| `use_custom_weights` | Always overrides Canvas's own group weights with your `group_weights` map (not only when Canvas leaves them at `0%`) |
| `group_weights` | Mapping of Canvas assignment group IDs (with group-name fallback, or keys starting with `Formative` / `Summative` for virtual prefix splitting) to percentage weights |

## Deployment

`.github/workflows/deploy.yml` builds and publishes the dashboard to GitHub Pages without committing personal grade data into Git history:

- **When it runs:** twice daily (`17 23,11 * * *` UTC, off the top-of-the-hour queue), on pushes to `main` touching `build_grades.py`, `template.html`, `weights.json`, `weights.example.json`, or `.github/workflows/deploy.yml`, and on demand from the Actions tab. Automatic scheduled and push runs are skipped on the public template repository (`Dummkopfss/canvas-tracker`) unless triggered manually via `workflow_dispatch`.
- **What it does:** the `build` job runs `python build_grades.py` on Python `3.13` using repository secrets, verifies `docs/index.html` is non-empty, and uploads `docs/` as a Pages artifact; a separate `deploy` job publishes it to `github-pages`.
- **Privacy setup:** GitHub Pro and GitHub Team (including the Student Developer Pack) only allow publishing Pages *from* a private repository—the published Pages site itself remains publicly accessible on the internet. Private Pages access control (restricting access to users with read access to the repository) is only available for project sites inside **GitHub Enterprise Cloud** organizations. Unless your repository is inside an Enterprise Cloud organization with private Pages visibility enabled, run the dashboard locally (keeping `docs/index.html` local only) rather than deploying personal grades to GitHub Pages. If you do deploy from an Enterprise Cloud org, click **Use this template** to create a **Private** repository, set **Settings -> Pages -> Source** to **GitHub Actions**, restrict Pages visibility to private, and add `CANVAS_BASE_URL`, `CANVAS_TOKEN`, and optionally `CANVAS_TOKEN_EXPIRES` under **Settings -> Secrets and variables -> Actions**.
- **Keeping custom weights in CI:** `weights.json` is listed in `.gitignore` so personal enrollment data stays out of the public template. If you customize `weights.json` in your private repository, remove `weights.json` from `.gitignore` in that private repository so scheduled Actions runs use your exact course units and weights.

## Known limitations

- **Canvas gradebook discrepancies.** If an instructor applies unrecorded extra credit, curves final grades outside Canvas, or configures complex grading rules not exposed by the standard REST endpoints, the computed percentage may differ slightly from Canvas's official total (`build_grades.py` prints a warning to `stderr` if the difference exceeds `0.15%`). This drift check is skipped when `use_custom_weights` is `true` or when `hide_final_grades` is enabled on the course.
- **Single-group `FA#`/`SA#` detection relies on title prefixes.** Custom prefix bucketing expects assignment titles to begin with `FA` / `Formative` or `SA` / `Summative`; differently named items inside an unsplit group receive `0%` weight until categorized or given explicit weights. Synthesized virtual `FA`/`SA` groups reset `drop_lowest`, `drop_highest`, and `never_drop` to zero/empty.
- **What-If scores are browser-local and clamped.** Simulated edits are saved in your browser's `localStorage` (`canvas-tracker:whatif:v2`) and do not sync across devices. Typed What-If inputs are clamped to `[0, points_possible]`, whereas extra-credit scores above `100%` are supported when coming from Canvas.
- **Sequential course fetching.** Courses are queried one by one rather than concurrently to stay well within Canvas API rate limits; accounts with many active enrollments take a few seconds to sync.
- **Access token expiration.** Canvas tokens generated with an expiration date stop authenticating once expired until rotated in your repository secrets.

## Project structure

```text
canvas-tracker/
├── .github/workflows/deploy.yml   # scheduled build and GitHub Pages artifact deployment
├── assets/figure1.png             # dashboard preview screenshot
├── build_grades.py                # Canvas API client, grade calculator, and HTML builder
├── template.html                  # self-contained dashboard UI and client-side What-If engine
├── test_grades.py                 # unit tests for Python pipeline and Node.js grade engine parity
├── weights.example.json           # starter grading scale and configuration template
├── .env.example                   # sample environment variables for local runs
├── .gitignore
├── LICENSE
└── README.md
```

# Canvas Grade Tracker

I wanted one fast, private page where I could see all my Canvas grades, upcoming deadlines, and overall credit-weighted standing without clicking through seven separate course shells or recalculating percentages by hand every time a score drops—especially in classes where the syllabus uses weighted categories that were never configured in Canvas.

This is a zero-dependency Python 3.13+ script that pulls your active courses, assignment groups, drop rules, and submissions from the Canvas REST API, applies your grading scale and custom weight overrides from `weights.json`, and compiles everything into a single static dashboard (`docs/index.html`) with live client-side **What-If** simulation.

<img width="2514" height="1312" alt="image" src="https://github.com/user-attachments/assets/ba14c581-f079-48dc-9e09-11cd0e423c4b" />

## Features

- **Standard library only.** No `pip install`: it uses Python's built-in `urllib`, `json`, `re`, `pathlib`, `datetime`, `email.utils`, and `http.client` modules. Requires Python 3.13 or newer.
- **Cross-course GPA/QPA aggregation.** Weights each academic course by its credit units against a configurable descending grade scale (`weights.json`) to show your overall average alongside individual course letter grades, numeric equivalents, percentages, and exact margins to the next grade bracket.
- **Full Canvas group and drop-rule math.** Supports weighted assignment groups, unweighted total points, `drop_lowest`, `drop_highest`, and `never_drop` protection rules—verified against Canvas's reported `computed_current_score` during builds.
- **Syllabus weight overrides and prefix bucketing.** When an instructor leaves Canvas group weights at `0%` or puts everything under a single `"Assignments"` group, enabling `use_custom_weights` applies your `group_weights` map—and automatically buckets assignments prefixed with `FA#` / `Formative` and `SA#` / `Summative` into separate weighted groups.
- **Client-side What-If simulator.** Enter hypothetical scores directly on any graded or ungraded item to recalculate group subtotals, course percentages, letter tiers, and overall GPA/QPA in real time. Edits persist in `localStorage` across refreshes and can be cleared in one click.
- **Clutter filtering and semester grouping.** Hides pass/fail or manually hidden shells behind a toggle, normalizes term labels into unified semester views, and aggregates upcoming 14-day deadlines across visible courses.
- **Fault-tolerant, hardened API client.** Handles `Link`-header pagination with loop detection and same-origin HTTPS enforcement, paces leaky-bucket rate limits via `X-Rate-Limit-Remaining`, honors HTTP `429` and throttled `403` `Retry-After` headers with exponential backoff, validates configuration schemas before fetching, redacts tokens from error logs, and safely escapes embedded JSON payloads and external links against HTML injection.
- **Token expiry reminders.** Optionally tracks `CANVAS_TOKEN_EXPIRES` (`YYYY-MM-DD`) and displays a warning banner starting 14 days before your personal access token expires.

## How it works

1. `build_grades.py` loads environment variables (from `.env` if present or the process environment) and validates `weights.json`—automatically bootstrapping `weights.json` from `weights.example.json` on a fresh clone.
2. Active enrollments are fetched from `/api/v1/courses`, skipping deleted or completed shells, followed by paginated requests for each course's `/assignment_groups` and `/students/submissions`.
3. Any newly discovered course is added to `weights.json` with default settings (detecting pass/fail shells from assignment grading types so they start hidden and non-credited, and copying each assignment group's Canvas ID and weight so you can customize units or syllabus overrides afterward).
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
| `scale` | Descending list of `{ "minimum", "letter", "qpa" }` grade cutoffs |
| `units` | Credit weight of the course in the overall GPA/QPA calculation |
| `include_in_gpa` | Whether the course counts toward your overall average (set `false` for pass/fail or non-credit shells) |
| `hidden` | Whether the course starts collapsed behind the **Show non-academic** toggle |
| `use_custom_weights` | Overrides Canvas's own group weights with your `group_weights` map |
| `group_weights` | Mapping of Canvas assignment group IDs (or keys starting with `Formative` / `Summative` for virtual prefix splitting) to percentage weights |

## Deployment

`.github/workflows/deploy.yml` builds and publishes the dashboard to GitHub Pages without committing personal grade data into Git history:

- **When it runs:** twice daily (`17 23,11 * * *` UTC, off the top-of-the-hour queue), on pushes to `main` touching the script, template, weights, or workflow, and on demand from the Actions tab.
- **What it does:** the `build` job runs `python build_grades.py` using repository secrets, verifies `docs/index.html` is non-empty, and uploads `docs/` as a Pages artifact; a separate `deploy` job publishes it to `github-pages`.
- **Privacy setup:** click **Use this template** to create a **Private** repository, set **Settings -> Pages -> Source** to **GitHub Actions**, and verify that Pages access control is set to **Private** (available on GitHub Pro / Student Developer Pack / Enterprise—if your plan only supports public Pages sites, run the dashboard locally instead of publishing personal grades online). Add `CANVAS_BASE_URL`, `CANVAS_TOKEN`, and optionally `CANVAS_TOKEN_EXPIRES` under **Settings -> Secrets and variables -> Actions**.
- **Keeping custom weights in CI:** `weights.json` is listed in `.gitignore` so personal enrollment data stays out of the public template. If you customize `weights.json` in your private repository, remove `weights.json` from `.gitignore` in that private repository so scheduled Actions runs use your exact course units and weights.

## Known limitations

- **Canvas gradebook discrepancies.** If an instructor applies unrecorded extra credit, curves final grades outside Canvas, or configures complex grading rules not exposed by the standard REST endpoints, the computed percentage may differ slightly from Canvas's official total (`build_grades.py` prints a warning to `stderr` if the difference exceeds `0.15%`).
- **Single-group `FA#`/`SA#` detection relies on title prefixes.** Custom prefix bucketing expects assignment titles to begin with `FA` / `Formative` or `SA` / `Summative`; differently named items inside an unsplit group receive `0%` weight until categorized or given explicit weights.
- **What-If scores are browser-local.** Simulated edits are saved in your browser's `localStorage` (`canvas-tracker:whatif:v2`) and do not sync across devices.
- **Sequential course fetching.** Courses are queried one by one rather than concurrently to stay well within Canvas API rate limits; accounts with many active enrollments take a few seconds to sync.
- **Access token expiration.** Canvas tokens generated with an expiration date stop authenticating once expired until rotated in your repository secrets.

## Project structure

```text
canvas-tracker/
├── .github/workflows/deploy.yml   # scheduled build and GitHub Pages artifact deployment
├── build_grades.py                # Canvas API client, grade calculator, and HTML builder
├── template.html                  # self-contained dashboard UI and client-side What-If engine
├── test_grades.py                 # unit tests for Python pipeline and Node.js grade engine parity
├── weights.example.json           # starter grading scale and configuration template
├── .env.example                   # sample environment variables for local runs
├── .gitignore
├── LICENSE
└── README.md
```

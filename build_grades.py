import datetime
import email.utils
import http.client
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


# ── Paths and network settings ──
PROJECT_ROOT = Path(__file__).resolve().parent
WEIGHTS_PATH = PROJECT_ROOT / "weights.json"
EXAMPLE_WEIGHTS_PATH = PROJECT_ROOT / "weights.example.json"
OUTPUT_PATH = PROJECT_ROOT / "docs" / "index.html"
REQUEST_TIMEOUT = 30
MAX_RATE_LIMIT_RETRIES = 3


def load_env(env_path: Path = PROJECT_ROOT / ".env") -> None:
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def write_text_atomically(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = path.stat().st_mode & 0o777
    except FileNotFoundError:
        mode = 0o644
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(text)
        os.chmod(temporary_path, mode)
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


# ── Canvas API ──
def api_get(url: str, token: str) -> tuple[object, str | None]:
    safe_url = url.replace(token, "[REDACTED]")
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "canvas-tracker/1.0",
        },
    )
    for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                payload = json.loads(response.read().decode("utf-8"))
                return payload, response.headers.get("Link")
        except urllib.error.HTTPError as error:
            if error.code == 429 and attempt < MAX_RATE_LIMIT_RETRIES:
                retry_after = error.headers.get("Retry-After", "")
                try:
                    delay = max(0.0, float(retry_after))
                except ValueError:
                    try:
                        retry_date = email.utils.parsedate_to_datetime(retry_after)
                        delay = max(
                            0.0,
                            (retry_date - datetime.datetime.now(retry_date.tzinfo)).total_seconds(),
                        )
                    except (TypeError, ValueError, OverflowError):
                        delay = float(2**attempt)
                time.sleep(min(delay, 30.0))
                continue
            detail = error.read().decode("utf-8", errors="replace").replace(token, "[REDACTED]")
            raise RuntimeError(
                f"Canvas returned HTTP {error.code} for {safe_url}: {detail[:500]}"
            ) from error
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            json.JSONDecodeError,
        ) as error:
            safe_error = str(error).replace(token, "[REDACTED]")
            raise RuntimeError(f"Canvas request failed for {safe_url}: {safe_error}") from error
    raise RuntimeError(f"Canvas rate limit retries exhausted for {safe_url}")


def fetch_pages(url: str, token: str) -> list[dict]:
    origin = urllib.parse.urlsplit(url)
    if origin.scheme != "https" or not origin.netloc:
        raise RuntimeError("Canvas pagination requires an HTTPS URL.")
    items = []
    visited = set()
    while url:
        if url in visited:
            raise RuntimeError(f"Canvas pagination loop detected at {url}")
        visited.add(url)
        payload, link_header = api_get(url, token)
        if not isinstance(payload, list) or any(
            not isinstance(item, dict) for item in payload
        ):
            raise RuntimeError(f"Canvas returned an unexpected list payload for {url}")
        items.extend(payload)
        next_link = None
        for link in (link_header or "").split(","):
            match = re.match(r'\s*<([^>]+)>\s*;\s*rel="?([^";]+)"?', link)
            if match and match.group(2).strip() == "next":
                next_link = match.group(1)
                break
        if next_link:
            next_url = urllib.parse.urljoin(url, next_link)
            next_origin = urllib.parse.urlsplit(next_url)
            if next_origin.scheme != "https" or next_origin.netloc != origin.netloc:
                raise RuntimeError(f"Canvas returned an unsafe pagination URL: {next_url}")
            url = next_url
        else:
            url = ""
    return items


def fetch_courses(base_url: str, token: str) -> list[dict]:
    course_query = urllib.parse.urlencode(
        [
            ("enrollment_state", "active"),
            ("include[]", "term"),
            ("per_page", "100"),
        ]
    )
    courses = fetch_pages(f"{base_url}/api/v1/courses?{course_query}", token)
    active_courses = [
        course
        for course in courses
        if course.get("workflow_state") not in {"deleted", "completed"}
    ]
    group_query = urllib.parse.urlencode(
        [("include[]", "assignments"), ("per_page", "100")]
    )
    submission_query = urllib.parse.urlencode(
        [
            ("student_ids[]", "self"),
            ("include[]", "assignment"),
            ("per_page", "100"),
        ]
    )
    for course in active_courses:
        course_id = course.get("id")
        if course_id is None:
            continue
        groups_url = (
            f"{base_url}/api/v1/courses/{course_id}/assignment_groups?"
            f"{group_query}"
        )
        submissions_url = (
            f"{base_url}/api/v1/courses/{course_id}/students/submissions?"
            f"{submission_query}"
        )
        course["assignment_groups"] = fetch_pages(groups_url, token)
        course["submissions"] = fetch_pages(submissions_url, token)
    return active_courses


# ── Weights and grade data ──
DEFAULT_SCALE = [
    {"minimum": 93.0, "letter": "A", "qpa": 4.0},
    {"minimum": 90.0, "letter": "A-", "qpa": 3.7},
    {"minimum": 87.0, "letter": "B+", "qpa": 3.3},
    {"minimum": 83.0, "letter": "B", "qpa": 3.0},
    {"minimum": 80.0, "letter": "B-", "qpa": 2.7},
    {"minimum": 77.0, "letter": "C+", "qpa": 2.3},
    {"minimum": 73.0, "letter": "C", "qpa": 2.0},
    {"minimum": 70.0, "letter": "C-", "qpa": 1.7},
    {"minimum": 60.0, "letter": "D", "qpa": 1.0},
    {"minimum": 0.0, "letter": "F", "qpa": 0.0},
]


def load_weights() -> dict:
    if not WEIGHTS_PATH.exists():
        if EXAMPLE_WEIGHTS_PATH.exists():
            write_text_atomically(
                WEIGHTS_PATH,
                EXAMPLE_WEIGHTS_PATH.read_text(encoding="utf-8"),
            )
        else:
            starter = {
                "scale_label": "GPA",
                "scale": DEFAULT_SCALE,
                "courses": {},
            }
            write_text_atomically(
                WEIGHTS_PATH,
                json.dumps(starter, indent=2, ensure_ascii=False) + "\n",
            )
    try:
        data = json.loads(WEIGHTS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(f"Cannot read {WEIGHTS_PATH.name}: {error}") from error
    if not isinstance(data, dict) or not isinstance(data.get("scale"), list) or not data["scale"]:
        raise RuntimeError("weights.json must contain a non-empty 'scale' list.")
    if not isinstance(data.get("courses"), dict):
        raise RuntimeError("weights.json must contain a 'courses' object.")
    for item in data["scale"]:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("minimum"), (int, float))
            or not isinstance(item.get("letter"), str)
            or not isinstance(item.get("qpa"), (int, float))
        ):
            raise RuntimeError("Each grade scale row needs minimum, letter, and qpa.")
    return data


def ensure_course_entries(weights: dict, courses: list[dict]) -> bool:
    changed = False
    for course in courses:
        course_id = str(course.get("id", ""))
        if not course_id:
            continue
        groups = course.get("assignment_groups") or []
        if course_id not in weights["courses"]:
            non_acad = course.get("grading_standard_type") == "pass_fail"
            group_weights = {
                (g.get("name") or "Assignments"): float(g.get("group_weight") or 0.0)
                for g in groups
            }
            weights["courses"][course_id] = {
                "name": course.get("name") or f"Course {course_id}",
                "category": "non_academic" if non_acad else "academic",
                "units": 0.0 if non_acad else 3.0,
                "include_in_qpa": not non_acad,
                "hidden": non_acad,
                "use_custom_weights": False,
                "group_weights": group_weights,
            }
            changed = True
        else:
            entry = weights["courses"][course_id]
            if "units" not in entry:
                entry["units"] = float(entry.pop("weight", 3.0))
                changed = True
            if "include_in_qpa" not in entry:
                entry["include_in_qpa"] = True
                changed = True
            if "use_custom_weights" not in entry:
                entry["use_custom_weights"] = False
                changed = True
            gw = entry.setdefault("group_weights", {})
            for g in groups:
                g_name = g.get("name") or "Assignments"
                if g_name not in gw:
                    gw[g_name] = float(g.get("group_weight") or 0.0)
                    changed = True
    return changed


def assignment_records(
    groups: list[dict],
    submissions: list[dict],
    now: datetime.datetime,
) -> list[dict]:
    submissions_by_id = {
        str(submission.get("assignment_id")): submission
        for submission in submissions
        if submission.get("assignment_id") is not None
    }
    results = []
    for group in groups:
        rules = group.get("rules") or {}
        try:
            drop_lowest = max(0, int(group.get("drop_lowest") or 0))
            drop_highest = max(0, int(group.get("drop_highest") or 0))
        except (TypeError, ValueError):
            drop_lowest, drop_highest = 0, 0
        never_drop = list(group.get("never_drop") or [])
        if isinstance(rules, list):
            for rule in rules:
                if not isinstance(rule, dict):
                    continue
                rule_type = rule.get("rule_type") or rule.get("type")
                try:
                    value = max(0, int(rule.get("value") or 0))
                except (TypeError, ValueError):
                    value = 0
                if rule_type == "drop_lowest":
                    drop_lowest = max(drop_lowest, value)
                elif rule_type == "drop_highest":
                    drop_highest = max(drop_highest, value)
                elif rule_type == "never_drop":
                    never_drop.extend(rule.get("assignment_ids") or [])
                    never_drop.extend(
                        item.get("assignment_id")
                        for item in rule.get("rules") or []
                        if isinstance(item, dict) and item.get("assignment_id") is not None
                    )
        elif isinstance(rules, dict):
            try:
                drop_lowest = max(drop_lowest, int(rules.get("drop_lowest") or 0))
                drop_highest = max(drop_highest, int(rules.get("drop_highest") or 0))
            except (TypeError, ValueError):
                pass
            never_drop.extend(rules.get("never_drop") or [])
        never_drop = [
            item.get("assignment_id") if isinstance(item, dict) else item
            for item in never_drop
        ]

        group_weight = group.get("group_weight") or 0
        try:
            group_weight = float(group_weight)
        except (TypeError, ValueError):
            group_weight = 0.0
        for assignment in group.get("assignments") or []:
            if not isinstance(assignment, dict) or assignment.get("published") is False:
                continue
            try:
                points_possible = float(assignment.get("points_possible"))
            except (TypeError, ValueError):
                continue
            if points_possible <= 0:
                continue
            submission = submissions_by_id.get(str(assignment.get("id")), {})
            if submission.get("excused"):
                continue
            score = submission.get("score")
            if score is not None:
                try:
                    score = float(score)
                except (TypeError, ValueError):
                    score = None
            due_at = assignment.get("due_at")
            results.append(
                {
                    "id": assignment.get("id"),
                    "group_id": group.get("id"),
                    "group_name": group.get("name") or "Assignments",
                    "group_weight": group_weight,
                    "drop_lowest": drop_lowest,
                    "drop_highest": drop_highest,
                    "never_drop": [str(item) for item in never_drop],
                    "name": assignment.get("name") or "Untitled assignment",
                    "points_possible": points_possible,
                    "score": score,
                    "due_at": due_at,
                    "html_url": assignment.get("html_url") or "",
                }
            )
    return results


def build_payload(
    courses: list[dict],
    weights: dict,
    token_expires: str,
    now: datetime.datetime,
) -> dict:
    payload_courses = []
    for course in courses:
        course_id = str(course.get("id"))
        config = weights["courses"].get(course_id) or {}
        try:
            units = max(0.0, float(config.get("units", 3.0)))
        except (TypeError, ValueError):
            units = 3.0
        include_in_qpa = bool(config.get("include_in_qpa", True))
        use_custom = bool(config.get("use_custom_weights", False))
        custom_group_weights = config.get("group_weights") or {}

        records = assignment_records(
            course.get("assignment_groups") or [],
            course.get("submissions") or [],
            now,
        )
        if use_custom:
            fa_key = next(
                (k for k in custom_group_weights if re.match(r"^\s*formative", k, re.I)),
                None,
            )
            sa_key = next(
                (k for k in custom_group_weights if re.match(r"^\s*summative", k, re.I)),
                None,
            )
            for rec in records:
                if rec["group_name"] in custom_group_weights and (
                    float(custom_group_weights[rec["group_name"]]) > 0
                    or not (fa_key or sa_key)
                ):
                    rec["group_weight"] = float(custom_group_weights[rec["group_name"]])
                elif fa_key and re.match(r"^\s*(FA(?:\s*\d|\b)|Formative)", rec["name"], re.I):
                    rec["group_id"] = f"{course_id}:virtual-fa"
                    rec["group_name"] = fa_key
                    rec["group_weight"] = float(custom_group_weights[fa_key])
                elif sa_key and re.match(r"^\s*(SA(?:\s*\d|\b)|Summative)", rec["name"], re.I):
                    rec["group_id"] = f"{course_id}:virtual-sa"
                    rec["group_name"] = sa_key
                    rec["group_weight"] = float(custom_group_weights[sa_key])
                else:
                    rec["group_weight"] = 0.0

        term_obj = course.get("term")
        raw_term = (term_obj.get("name") if isinstance(term_obj, dict) else "") or ""
        sem_match = re.match(r"^(SY\s+\d{4}\s+\d+(?:st|nd|rd|th)\s+Sem)", raw_term, re.I)
        term_name = sem_match.group(1) if sem_match else (raw_term or "Other")

        payload_courses.append(
            {
                "id": course_id,
                "name": course.get("name") or f"Course {course_id}",
                "term": term_name,
                "category": config.get("category", "academic" if include_in_qpa else "non_academic"),
                "hidden": bool(config.get("hidden", not include_in_qpa)),
                "units": units,
                "include_in_qpa": include_in_qpa,
                "weighted_groups": use_custom or bool(
                    course.get("apply_assignment_group_weights")
                ),
                "assignments": records,
            }
        )
    scale_label = str(weights.get("scale_label") or "GPA").strip() or "GPA"
    return {
        "courses": payload_courses,
        "scale": weights["scale"],
        "scale_label": scale_label,
        "token_expires": token_expires,
        "generated_at": now.isoformat(),
    }


# ── Single-file dashboard ──
def build_html(payload: dict) -> str:
    data_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    data_json = (
        data_json.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    return """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="dark">
  <title>Canvas Grade Tracker</title>
  <style>
    :root {
      color-scheme: dark;
      --bg: #181616;
      --panel: #211e1e;
      --panel-alt: #282424;
      --panel-hover: #2d2929;
      --text: #dcd7ba;
      --text-soft: #c5c9c5;
      --muted: #8a9a8a;
      --green: #98bb6c;
      --blue: #7fb4ca;
      --teal: #8ea4a2;
      --orange: #e6c384;
      --red: #e46876;
      --border: #363131;
      --border-strong: #464040;
      --focus: #a3d4d5;
      font: 15px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--text-soft);
      font-variant-numeric: tabular-nums;
    }
    header {
      border-bottom: 1px solid var(--border);
      background: linear-gradient(180deg, #1d1a1a 0%, var(--bg) 100%);
    }
    .header-inner {
      max-width: 1180px;
      margin: auto;
      padding: 1.6rem clamp(1rem, 4vw, 3rem) 1.35rem;
    }
    .header-bar {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 1rem;
      flex-wrap: wrap;
    }
    h1 {
      margin: 0;
      color: var(--text);
      font-size: clamp(1.5rem, 3.2vw, 2.15rem);
      letter-spacing: -0.02em;
    }
    h2 {
      color: var(--text);
      font-size: 1.05rem;
      font-weight: 600;
      letter-spacing: 0.01em;
    }
    h3 {
      margin: 0;
      color: var(--text);
      font-size: 0.98rem;
      line-height: 1.35;
    }
    .meta { color: var(--muted); font-size: .82rem; }
    .header-actions {
      display: flex;
      gap: .55rem;
      flex-wrap: wrap;
    }
    .warning {
      display: none;
      margin-top: 1rem;
      padding: .75rem 1rem;
      border: 1px solid rgba(230, 195, 132, 0.45);
      color: var(--orange);
      background: rgba(230, 195, 132, 0.08);
      border-radius: .5rem;
      font-size: .88rem;
    }
    main {
      max-width: 1180px;
      margin: auto;
      padding: 1.5rem clamp(1rem, 4vw, 3rem) 4rem;
    }
    .summary {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
      gap: .85rem;
    }
    .tile, .course {
      border: 1px solid var(--border);
      border-radius: .75rem;
      background: var(--panel);
    }
    .tile {
      padding: 1rem 1.25rem;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
    }
    .tile-top {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: .5rem;
    }
    .tile-label {
      color: var(--muted);
      font-size: .75rem;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: .08em;
    }
    .sim-badge {
      display: none;
      padding: .12rem .45rem;
      border-radius: 999px;
      font-size: .68rem;
      font-weight: 600;
      letter-spacing: .04em;
      text-transform: uppercase;
      color: var(--orange);
      background: rgba(230, 195, 132, 0.14);
      border: 1px solid rgba(230, 195, 132, 0.35);
    }
    .sim-badge.is-active { display: inline-block; }
    .tile-value {
      margin-top: .3rem;
      color: var(--green);
      font-size: 1.85rem;
      font-weight: 700;
      line-height: 1.2;
    }
    .tile-value.neutral { color: var(--text); }
    .section-heading { margin: 2rem 0 .85rem; }
    .courses {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(460px, 1fr));
      gap: 1rem;
      align-items: start;
    }
    .course {
      padding: 1.15rem 1.2rem;
      transition: border-color .15s ease;
    }
    .course:hover { border-color: var(--border-strong); }
    .course-head {
      display: flex;
      justify-content: space-between;
      gap: 1rem;
      align-items: flex-start;
    }
    .course-meta {
      display: flex;
      align-items: center;
      gap: .45rem;
      flex-wrap: wrap;
      margin-top: .35rem;
    }
    .pill {
      display: inline-block;
      padding: .1rem .48rem;
      border-radius: .35rem;
      background: var(--panel-alt);
      border: 1px solid var(--border);
      color: var(--muted);
      font-size: .75rem;
    }
    .pill.non-qpa {
      color: var(--teal);
      border-color: rgba(142, 164, 162, 0.35);
    }
    .grade {
      color: var(--green);
      text-align: right;
      white-space: nowrap;
      font-size: 1.15rem;
      font-weight: 700;
      line-height: 1.25;
    }
    .grade small {
      display: block;
      color: var(--muted);
      font-size: .78rem;
      font-weight: 400;
    }
    .grade .delta {
      display: block;
      color: var(--muted);
      font-size: .72rem;
      font-weight: 400;
      opacity: .85;
    }
    .tier-a { color: var(--green); }
    .tier-b { color: var(--blue); }
    .tier-c { color: var(--orange); }
    .tier-d { color: var(--red); }
    .tier-nonqpa { color: var(--teal); }
    .progress {
      height: .42rem;
      margin: .85rem 0;
      background: #2f2a2a;
      border-radius: 999px;
      overflow: hidden;
    }
    .progress span {
      display: block;
      height: 100%;
      background: var(--green);
      border-radius: 999px;
      transition: width .2s ease, background-color .2s ease;
    }
    .progress span.tier-a { background: var(--green); }
    .progress span.tier-b { background: var(--blue); }
    .progress span.tier-c { background: var(--orange); }
    .progress span.tier-d { background: var(--red); }
    .progress span.tier-nonqpa { background: var(--teal); }
    details { margin-top: .75rem; }
    summary {
      color: var(--teal);
      cursor: pointer;
      font-size: .86rem;
      user-select: none;
    }
    summary:hover { color: var(--text); }
    .reset-btn {
      padding: .45rem .8rem;
      background: var(--panel);
      color: var(--text-soft);
      border: 1px solid var(--border);
      border-radius: .45rem;
      cursor: pointer;
      font-size: .82rem;
      transition: border-color .15s ease, color .15s ease, background-color .15s ease;
    }
    .reset-btn:hover {
      border-color: var(--teal);
      color: var(--text);
      background: var(--panel-alt);
    }
    .reset-btn.has-edits {
      border-color: rgba(230, 195, 132, 0.55);
      color: var(--orange);
    }
    .term-select {
      padding: .45rem .65rem;
      background: var(--panel);
      color: var(--text-soft);
      border: 1px solid var(--border);
      border-radius: .45rem;
      font-size: .82rem;
      cursor: pointer;
    }
    .term-select:hover, .term-select:focus {
      border-color: var(--teal);
      color: var(--text);
      outline: none;
    }
    .group-block { margin-top: .95rem; }
    .group-header {
      display: flex;
      justify-content: space-between;
      font-size: .78rem;
      color: var(--orange);
      border-bottom: 1px dashed var(--border);
      padding-bottom: .25rem;
      margin-bottom: .45rem;
    }
    .assignment-list { display: grid; gap: .4rem; margin-top: .4rem; }
    .assignment {
      display: grid;
      grid-template-columns: minmax(0, 1fr) auto;
      gap: .6rem 1rem;
      padding: .6rem .75rem;
      background: var(--panel-alt);
      border: 1px solid transparent;
      border-radius: .45rem;
    }
    .assignment.is-simulated {
      border-color: rgba(230, 195, 132, 0.4);
    }
    .assignment a {
      color: var(--text);
      text-decoration-color: var(--border-strong);
      text-underline-offset: 2px;
    }
    .assignment a:hover { text-decoration-color: var(--teal); }
    .assignment-meta {
      color: var(--muted);
      font-size: .78rem;
      margin-top: .15rem;
    }
    .whatif {
      width: 7.2rem;
      align-self: center;
      padding: .42rem .55rem;
      color: var(--text);
      background: var(--bg);
      border: 1px solid var(--border);
      border-radius: .38rem;
      font-size: .84rem;
      font-variant-numeric: tabular-nums;
    }
    .whatif.is-simulated {
      border-color: var(--orange);
      color: var(--orange);
    }
    .whatif:focus { outline: 2px solid var(--focus); outline-offset: 1px; }
    .deadline-list { display: grid; gap: .5rem; }
    .deadline {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 1rem;
      padding: .7rem .95rem;
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: .55rem;
      font-size: .9rem;
    }
    .empty { color: var(--muted); padding: .6rem 0; font-size: .9rem; }
    footer {
      margin-top: 2.25rem;
      padding-top: 1.25rem;
      border-top: 1px solid var(--border);
      color: var(--muted);
      font-size: .8rem;
    }
    @media (max-width: 640px) {
      .courses { grid-template-columns: 1fr; }
      .assignment { grid-template-columns: 1fr; }
      .whatif { width: 100%; }
      .deadline { align-items: flex-start; flex-direction: column; gap: .2rem; }
    }
  </style>
</head>
<body>
  <header>
    <div class="header-inner">
      <div class="header-bar">
        <h1>Canvas Grade Tracker</h1>
        <div class="header-actions">
          <select id="term-filter" class="term-select" aria-label="Filter by term"></select>
          <button id="toggle-expand" class="reset-btn" type="button">Expand All</button>
          <button id="toggle-nonacad" class="reset-btn" type="button">Show Non-Academic (0)</button>
          <button id="reset-whatif" class="reset-btn" type="button">Reset What-If Edits</button>
        </div>
      </div>
      <div id="expiry-warning" class="warning" role="status"></div>
    </div>
  </header>
  <main>
    <section class="summary" aria-label="Grade summary">
      <div class="tile">
        <div class="tile-top">
          <div id="overall-label" class="tile-label">Overall GPA</div>
          <span id="sim-badge" class="sim-badge">Simulated</span>
        </div>
        <div id="overall-qpa" class="tile-value">—</div>
      </div>
      <div class="tile">
        <div class="tile-top"><div class="tile-label">Courses</div></div>
        <div id="course-count" class="tile-value neutral">0</div>
      </div>
      <div class="tile">
        <div class="tile-top"><div class="tile-label">Upcoming (14 days)</div></div>
        <div id="deadline-count" class="tile-value neutral">0</div>
      </div>
    </section>
    <h2 class="section-heading">Courses</h2>
    <section id="courses" class="courses" aria-live="polite"></section>
    <h2 class="section-heading">Upcoming deadlines</h2>
    <section id="deadlines" class="deadline-list"></section>
    <footer id="updated"></footer>
  </main>
  <script id="grade-data" type="application/json">""" + data_json + """</script>
  <script>
    "use strict";
    const data = JSON.parse(document.getElementById("grade-data").textContent);
    const scaleLabel = data.scale_label || "GPA";
    document.getElementById("overall-label").textContent = `Overall ${scaleLabel}`;
    const STORAGE_KEY = `canvas-tracker:whatif:${data.courses.map(c => c.id).sort().join(",")}`;
    const now = new Date();
    const whatIfScores = new Map();
    try {
      const saved = JSON.parse(localStorage.getItem(STORAGE_KEY) || "[]");
      if (Array.isArray(saved)) {
        for (const [k, v] of saved) {
          if (typeof k === "string" && typeof v === "number" && Number.isFinite(v)) {
            whatIfScores.set(k, v);
          }
        }
      }
    } catch {}
    const persistWhatIf = () => {
      try {
        if (whatIfScores.size === 0) localStorage.removeItem(STORAGE_KEY);
        else localStorage.setItem(STORAGE_KEY, JSON.stringify([...whatIfScores.entries()]));
      } catch {}
    };
    let showNonAcademic = false;
    let allExpanded = false;
    const syTerms = [...new Set(
      data.courses.map(c => c.term || "Other").filter(t => /^SY\\s+\\d{4}/i.test(t))
    )].sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
    const otherTerms = [...new Set(
      data.courses.map(c => c.term || "Other").filter(t => !/^SY\\s+\\d{4}/i.test(t))
    )].sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
    const terms = [...syTerms, ...otherTerms];
    let selectedTerm = syTerms.at(-1) || "ALL";
    const termSelect = document.getElementById("term-filter");
    if (terms.length <= 1) {
      termSelect.style.display = "none";
      selectedTerm = "ALL";
    } else {
      for (const term of terms) {
        const opt = document.createElement("option");
        opt.value = term;
        opt.textContent = term;
        if (term === selectedTerm) opt.selected = true;
        termSelect.append(opt);
      }
      const allOpt = document.createElement("option");
      allOpt.value = "ALL";
      allOpt.textContent = "All Terms";
      termSelect.append(allOpt);
    }
    const scale = [...data.scale].sort((a, b) => b.minimum - a.minimum);
    const scoreToGrade = score => scale.find(item => score >= item.minimum) || scale.at(-1);
    const nextHigherTier = score => {
      for (let i = scale.length - 1; i >= 0; i--) {
        if (scale[i].minimum > score) return scale[i];
      }
      return null;
    };
    const tierClass = letter => {
      const base = String(letter || "").trim().toUpperCase()[0];
      if (base === "A") return "tier-a";
      if (base === "B") return "tier-b";
      if (base === "C") return "tier-c";
      return "tier-d";
    };
    const scoreKey = (course, assignment) => `${course.id}:${assignment.id}`;
    const dateFormatter = new Intl.DateTimeFormat(undefined, {
      month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit"
    });
    const dateLabel = value => {
      const date = new Date(value);
      return Number.isNaN(date.getTime()) ? "Invalid date" : dateFormatter.format(date);
    };

    function effectiveScore(course, assignment) {
      const override = whatIfScores.get(scoreKey(course, assignment));
      return override === undefined ? assignment.score : override;
    }

    function courseResult(course) {
      const groups = new Map();
      const included = [];
      for (const assignment of course.assignments) {
        if (!groups.has(assignment.group_id)) groups.set(assignment.group_id, []);
        groups.get(assignment.group_id).push(assignment);
      }
      const calculated = [];
      const groupPercents = new Map();
      for (const [groupId, assignments] of groups.entries()) {
        const eligible = assignments.map(assignment => ({
          assignment, score: effectiveScore(course, assignment)
        })).filter(item => item.score !== null && Number.isFinite(item.score));
        if (!eligible.length) continue;
        const rule = eligible[0].assignment;
        const protectedIds = new Set(rule.never_drop);
        const droppable = eligible.filter(item => !protectedIds.has(String(item.assignment.id)))
          .sort((a, b) => a.score / a.assignment.points_possible - b.score / b.assignment.points_possible);
        const removed = new Set();
        for (const item of droppable.slice(0, rule.drop_lowest)) removed.add(item);
        if (rule.drop_highest > 0) {
          for (const item of droppable.slice(-rule.drop_highest)) removed.add(item);
        }
        const kept = eligible.filter(item => !removed.has(item));
        included.push(...kept);
        const possible = kept.reduce((sum, item) => sum + item.assignment.points_possible, 0);
        if (possible > 0) {
          const pct = kept.reduce((sum, item) => sum + item.score, 0) / possible * 100;
          groupPercents.set(String(groupId), pct);
          calculated.push({
            percent: pct,
            weight: Number(rule.group_weight) || 0
          });
        }
      }
      if (!calculated.length) return { percent: null, grade: null, groupPercents };
      let percent;
      if (course.weighted_groups) {
        const weighted = calculated.filter(group => group.weight > 0);
        const totalWeight = weighted.reduce((sum, group) => sum + group.weight, 0);
        percent = totalWeight
          ? weighted.reduce((sum, group) => sum + group.percent * group.weight, 0) / totalWeight
          : null;
      } else {
        const possible = included.reduce((sum, item) => sum + item.assignment.points_possible, 0);
        percent = possible
          ? included.reduce((sum, item) => sum + item.score, 0) / possible * 100
          : null;
      }
      return { percent, grade: percent === null ? null : scoreToGrade(percent), groupPercents };
    }

    function updateGrades() {
      const hasEdits = whatIfScores.size > 0;
      document.getElementById("sim-badge").classList.toggle("is-active", hasEdits);
      const resetBtn = document.getElementById("reset-whatif");
      resetBtn.classList.toggle("has-edits", hasEdits);
      resetBtn.textContent = hasEdits
        ? `Reset What-If Edits (${whatIfScores.size})`
        : "Reset What-If Edits";

      const results = [];
      for (const course of data.courses) {
        if (selectedTerm !== "ALL" && (course.term || "Other") !== selectedTerm) continue;
        const result = courseResult(course);
        const card = document.querySelector(`[data-course="${CSS.escape(course.id)}"]`);
        if (card) {
          for (const gScore of card.querySelectorAll("[data-group-score]")) {
            const pct = result.groupPercents.get(gScore.dataset.groupScore);
            gScore.textContent = pct === undefined ? "—" : `${pct.toFixed(1)}%`;
          }
          const grade = card.querySelector(".grade");
          const fill = card.querySelector(".progress span");
          const delta = grade.querySelector(".delta");
          grade.className = "grade";
          if (fill) fill.className = "";
          if (!course.include_in_qpa) {
            const total = course.assignments.length;
            const done = course.assignments.filter(a => {
              const s = effectiveScore(course, a);
              return s !== null && s > 0;
            }).length;
            const completion = total ? (done / total) * 100 : 0;
            grade.classList.add("tier-nonqpa");
            grade.firstChild.textContent = total > 0 && done === total ? "PASS" : `${done} / ${total}`;
            grade.querySelector("small").textContent = "Pass/Fail";
            if (delta) delta.textContent = total > done ? `${total - done} remaining` : "Complete";
            if (fill) {
              fill.classList.add("tier-nonqpa");
              fill.style.width = `${completion}%`;
            }
          } else if (result && result.percent !== null) {
            const cls = tierClass(result.grade.letter);
            const next = nextHigherTier(result.percent);
            grade.classList.add(cls);
            grade.firstChild.textContent = `${result.grade.letter} · ${result.grade.qpa.toFixed(2)}`;
            grade.querySelector("small").textContent = `${result.percent.toFixed(1)}%`;
            if (delta) {
              delta.textContent = next
                ? `+${(next.minimum - result.percent).toFixed(1)}% to ${next.letter}`
                : "Top bracket";
            }
            if (fill) {
              fill.classList.add(cls);
              fill.style.width = `${Math.max(0, Math.min(100, result.percent))}%`;
            }
          } else {
            grade.firstChild.textContent = "—";
            grade.querySelector("small").textContent = "No graded work";
            if (delta) delta.textContent = "";
            if (fill) fill.style.width = "0%";
          }
        }
        if (result && result.percent !== null) results.push({ course, result });
      }
      const qpaEligible = results.filter(item => item.course.include_in_qpa && item.course.units > 0);
      const weightTotal = qpaEligible.reduce((sum, item) => sum + item.course.units, 0);
      const overall = weightTotal
        ? qpaEligible.reduce((sum, item) => sum + item.result.grade.qpa * item.course.units, 0) / weightTotal
        : null;
      document.getElementById("overall-qpa").textContent = overall === null ? "—" : overall.toFixed(3);
    }

    function render() {
      const root = document.getElementById("courses");
      root.replaceChildren();
      const termCourses = data.courses.filter(
        c => selectedTerm === "ALL" || (c.term || "Other") === selectedTerm
      );
      const hiddenCount = termCourses.filter(c => c.hidden).length;
      const toggleBtn = document.getElementById("toggle-nonacad");
      toggleBtn.style.display = hiddenCount ? "inline-block" : "none";
      toggleBtn.textContent = showNonAcademic
        ? `Hide Non-Academic (${hiddenCount})`
        : `Show Non-Academic (${hiddenCount})`;

      const visibleCourses = termCourses.filter(c => showNonAcademic || !c.hidden);
      const deadlines = [];
      for (const course of visibleCourses) {
        for (const assignment of course.assignments) {
          const due = assignment.due_at ? new Date(assignment.due_at) : null;
          if (due && due >= now && due <= new Date(now.getTime() + 14 * 86400000)) {
            deadlines.push({ course, assignment, due });
          }
        }
        const card = document.createElement("article");
        card.className = "course";
        card.dataset.course = course.id;
        const head = document.createElement("div");
        head.className = "course-head";
        const title = document.createElement("div");
        const heading = document.createElement("h3");
        heading.textContent = course.name;
        const meta = document.createElement("div");
        meta.className = "course-meta";
        const unitPill = document.createElement("span");
        unitPill.className = "pill";
        unitPill.textContent = `${course.units} ${course.units === 1 ? "unit" : "units"}`;
        const countPill = document.createElement("span");
        countPill.className = "pill";
        countPill.textContent = `${course.assignments.length} items`;
        meta.append(unitPill, countPill);
        if (!course.include_in_qpa) {
          const nonQpaPill = document.createElement("span");
          nonQpaPill.className = "pill non-qpa";
          nonQpaPill.textContent = `Non-${scaleLabel}`;
          meta.append(nonQpaPill);
        }
        title.append(heading, meta);
        const grade = document.createElement("div");
        grade.className = "grade";
        grade.append(document.createTextNode("—"));
        const percent = document.createElement("small");
        percent.textContent = "No graded work";
        const delta = document.createElement("span");
        delta.className = "delta";
        grade.append(percent, delta);
        head.append(title, grade);
        card.append(head);
        const bar = document.createElement("div");
        bar.className = "progress";
        const fill = document.createElement("span");
        bar.append(fill);
        card.append(bar);
        const details = document.createElement("details");
        details.open = allExpanded;
        const summary = document.createElement("summary");
        summary.textContent = "Assignments and What-If scores";
        details.append(summary);

        const byGroup = new Map();
        for (const assignment of course.assignments) {
          if (!byGroup.has(assignment.group_id)) byGroup.set(assignment.group_id, []);
          byGroup.get(assignment.group_id).push(assignment);
        }

        for (const groupAssignments of byGroup.values()) {
          const first = groupAssignments[0];
          const groupBlock = document.createElement("div");
          groupBlock.className = "group-block";
          const groupHeader = document.createElement("div");
          groupHeader.className = "group-header";
          const wText = course.weighted_groups ? `Weight: ${first.group_weight}%` : "Unweighted";
          const dropText = first.drop_lowest ? ` · Drop ${first.drop_lowest} lowest` : "";
          const nameSpan = document.createElement("span");
          nameSpan.textContent = first.group_name;
          const rightSpan = document.createElement("span");
          rightSpan.append(`${wText}${dropText} · `);
          const scoreSpan = document.createElement("strong");
          scoreSpan.dataset.groupScore = String(first.group_id);
          scoreSpan.textContent = "—";
          rightSpan.append(scoreSpan);
          groupHeader.append(nameSpan, rightSpan);
          groupBlock.append(groupHeader);

          const list = document.createElement("div");
          list.className = "assignment-list";
          for (const assignment of groupAssignments) {
            const isSim = whatIfScores.has(scoreKey(course, assignment));
            const row = document.createElement("div");
            row.className = isSim ? "assignment is-simulated" : "assignment";
            const label = document.createElement("div");
            const name = document.createElement("div");
            if (assignment.html_url) {
              try {
                const linkUrl = new URL(assignment.html_url);
                if (linkUrl.protocol === "https:" || linkUrl.protocol === "http:") {
                  const link = document.createElement("a");
                  link.href = linkUrl.href;
                  link.rel = "noopener noreferrer";
                  link.textContent = assignment.name;
                  name.append(link);
                } else {
                  name.textContent = assignment.name;
                }
              } catch {
                name.textContent = assignment.name;
              }
            } else name.textContent = assignment.name;
            const assignmentMeta = document.createElement("div");
            assignmentMeta.className = "assignment-meta";
            assignmentMeta.textContent = `${assignment.score === null ? "Not graded" : `${assignment.score} / ${assignment.points_possible}`} · due ${assignment.due_at ? dateLabel(assignment.due_at) : "not set"}`;
            label.append(name, assignmentMeta);
            const input = document.createElement("input");
            input.className = isSim ? "whatif is-simulated" : "whatif";
            input.type = "number";
            input.min = "0";
            input.step = "any";
            input.placeholder = `What-if / ${assignment.points_possible}`;
            input.value = whatIfScores.get(scoreKey(course, assignment)) ?? "";
            input.setAttribute("aria-label", `What-if score for ${assignment.name}`);
            input.addEventListener("input", () => {
              const value = input.value.trim();
              const num = Number(value);
              const active = value !== "" && Number.isFinite(num) && num >= 0;
              if (value === "" || !active) whatIfScores.delete(scoreKey(course, assignment));
              else whatIfScores.set(scoreKey(course, assignment), num);
              row.classList.toggle("is-simulated", active);
              input.classList.toggle("is-simulated", active);
              persistWhatIf();
              updateGrades();
            });
            row.append(label, input);
            list.append(row);
          }
          groupBlock.append(list);
          details.append(groupBlock);
        }
        card.append(details);
        root.append(card);
      }
      document.getElementById("course-count").textContent = String(visibleCourses.length);
      deadlines.sort((a, b) => a.due - b.due);
      document.getElementById("deadline-count").textContent = String(deadlines.length);
      const deadlineRoot = document.getElementById("deadlines");
      deadlineRoot.replaceChildren();
      if (!deadlines.length) {
        const empty = document.createElement("div");
        empty.className = "empty";
        empty.textContent = "No upcoming deadlines in the next 14 days.";
        deadlineRoot.append(empty);
      } else {
        for (const item of deadlines) {
          const row = document.createElement("div");
          row.className = "deadline";
          const label = document.createElement("span");
          label.textContent = `${item.course.name} · ${item.assignment.name}`;
          const time = document.createElement("span");
          time.className = "meta";
          time.textContent = dateLabel(item.assignment.due_at);
          row.append(label, time);
          deadlineRoot.append(row);
        }
      }
      updateGrades();
    }

    const expires = data.token_expires ? new Date(`${data.token_expires}T23:59:59`) : null;
    if (expires) {
      const days = Math.floor((expires - now) / 86400000);
      if (days <= 14) {
        const warning = document.getElementById("expiry-warning");
        warning.style.display = "block";
        warning.textContent = days < 0
          ? `Canvas token expired on ${data.token_expires}. Update the repository secret.`
          : `Canvas token expires ${data.token_expires} (${days} day${days === 1 ? "" : "s"} remaining). Update the repository secret.`;
      }
    }
    termSelect.addEventListener("change", () => {
      selectedTerm = termSelect.value;
      render();
    });
    const expandBtn = document.getElementById("toggle-expand");
    expandBtn.addEventListener("click", () => {
      allExpanded = !allExpanded;
      expandBtn.textContent = allExpanded ? "Collapse All" : "Expand All";
      for (const el of document.querySelectorAll("#courses details")) {
        el.open = allExpanded;
      }
    });
    document.getElementById("toggle-nonacad").addEventListener("click", () => {
      showNonAcademic = !showNonAcademic;
      render();
    });
    document.getElementById("reset-whatif").addEventListener("click", () => {
      whatIfScores.clear();
      persistWhatIf();
      render();
    });
    document.getElementById("updated").textContent =
      `Last synced ${dateLabel(data.generated_at)} · What-If scores are local to this page.`;
    render();
  </script>
</body>
</html>
"""


# ── Entrypoint ──
def main() -> int:
    load_env()
    base_url = os.environ.get("CANVAS_BASE_URL", "").strip().rstrip("/")
    token = os.environ.get("CANVAS_TOKEN", "").strip()
    token_expires = os.environ.get("CANVAS_TOKEN_EXPIRES", "").strip()
    if not base_url or not token:
        print("Set CANVAS_BASE_URL and CANVAS_TOKEN before running.", file=sys.stderr)
        return 2
    if not base_url.startswith("https://"):
        print("CANVAS_BASE_URL must use https://.", file=sys.stderr)
        return 2
    if token_expires:
        try:
            datetime.date.fromisoformat(token_expires)
        except ValueError:
            print("CANVAS_TOKEN_EXPIRES must use YYYY-MM-DD format.", file=sys.stderr)
            return 2
    try:
        weights = load_weights()
        courses = fetch_courses(base_url, token)
        if ensure_course_entries(weights, courses):
            write_text_atomically(
                WEIGHTS_PATH,
                json.dumps(weights, indent=2, ensure_ascii=False) + "\n",
            )
        now = datetime.datetime.now(datetime.timezone.utc)
        payload = build_payload(courses, weights, token_expires, now)
        write_text_atomically(OUTPUT_PATH, build_html(payload))
    except (RuntimeError, OSError, TypeError, ValueError) as error:
        print(f"Canvas grade sync failed: {error}", file=sys.stderr)
        return 1
    print(f"Built {OUTPUT_PATH.relative_to(PROJECT_ROOT)} for {len(courses)} courses.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

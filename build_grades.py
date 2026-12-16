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
TEMPLATE_PATH = PROJECT_ROOT / "template.html"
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
def _pace_rate_limit(headers: http.client.HTTPMessage) -> None:
    """Pause briefly if Canvas's leaky-bucket rate limit is running low."""
    remaining_raw = headers.get("X-Rate-Limit-Remaining")
    if remaining_raw is None:
        return
    try:
        remaining = float(remaining_raw)
        cost = float(headers.get("X-Request-Cost") or 1.0)
    except ValueError:
        return
    if remaining < max(25.0, cost * 5.0):
        time.sleep(1.5)


def _is_throttled_403(headers: http.client.HTTPMessage, detail: str) -> bool:
    """Distinguish Canvas 403 rate-limit throttling from ordinary 403 permission errors."""
    remaining_raw = headers.get("X-Rate-Limit-Remaining")
    if remaining_raw is not None:
        try:
            if float(remaining_raw) <= 0.0:
                return True
        except ValueError:
            pass
    return "rate limit exceeded" in detail.lower()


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
                _pace_rate_limit(response.headers)
                payload = json.loads(response.read().decode("utf-8"))
                return payload, response.headers.get("Link")
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace").replace(token, "[REDACTED]")
            is_throttled = error.code == 429 or (
                error.code == 403 and _is_throttled_403(error.headers, detail)
            )
            if is_throttled and attempt < MAX_RATE_LIMIT_RETRIES:
                retry_after = error.headers.get("Retry-After", "")
                try:
                    delay = max(0.0, float(retry_after))
                except ValueError:
                    try:
                        retry_date = email.utils.parsedate_to_datetime(retry_after)
                        delay = max(
                            0.0,
                            (
                                retry_date
                                - datetime.datetime.now(retry_date.tzinfo)
                            ).total_seconds(),
                        )
                    except (TypeError, ValueError, OverflowError):
                        delay = float(2**attempt)
                time.sleep(min(delay, 30.0))
                continue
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
            ("enrollment_type", "student"),
            ("enrollment_state", "active"),
            ("include[]", "term"),
            ("include[]", "total_scores"),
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


def load_weights(weights_path: Path = WEIGHTS_PATH) -> dict:
    if not weights_path.exists():
        if EXAMPLE_WEIGHTS_PATH.exists():
            write_text_atomically(
                weights_path,
                EXAMPLE_WEIGHTS_PATH.read_text(encoding="utf-8"),
            )
        else:
            starter = {
                "scale_label": "GPA",
                "scale": DEFAULT_SCALE,
                "courses": {},
            }
            write_text_atomically(
                weights_path,
                json.dumps(starter, indent=2, ensure_ascii=False) + "\n",
            )
    try:
        data = json.loads(weights_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(f"Cannot read {weights_path.name}: {error}") from error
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
    for course_id, entry in data["courses"].items():
        if not isinstance(entry, dict):
            raise RuntimeError(f"Course entry '{course_id}' in weights.json must be an object.")
        if "weight" in entry:
            raise RuntimeError(
                f"Course '{course_id}' uses legacy key 'weight'; rename it to 'units' in weights.json."
            )
        if "include_in_qpa" in entry:
            raise RuntimeError(
                f"Course '{course_id}' uses legacy key 'include_in_qpa'; rename it to 'include_in_gpa' in weights.json."
            )
        if "units" in entry and (
            isinstance(entry["units"], bool)
            or not isinstance(entry["units"], (int, float))
            or entry["units"] < 0
        ):
            raise RuntimeError(f"Course '{course_id}' units must be a number >= 0.")
        gw = entry.get("group_weights")
        if gw is not None:
            if not isinstance(gw, dict):
                raise RuntimeError(f"Course '{course_id}' group_weights must be an object.")
            for grp_key, val in gw.items():
                if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
                    raise RuntimeError(
                        f"Course '{course_id}' group weight '{grp_key}' must be a number >= 0."
                    )
    return data


def _is_pass_fail_course(course: dict) -> bool:
    """Detect pass/fail courses from assignment grading types rather than undocumented course fields."""
    grading_types = [
        a.get("grading_type")
        for g in course.get("assignment_groups") or []
        for a in g.get("assignments") or []
        if a.get("published") is not False and a.get("grading_type")
    ]
    return bool(grading_types) and all(
        gt in {"pass_fail", "not_graded"} for gt in grading_types
    )


def ensure_course_entries(weights: dict, courses: list[dict]) -> tuple[bool, list[str]]:
    changed = False
    new_courses: list[str] = []
    for course in courses:
        course_id = str(course.get("id", ""))
        if not course_id:
            continue
        groups = course.get("assignment_groups") or []
        course_name = course.get("name") or f"Course {course_id}"
        if course_id not in weights["courses"]:
            non_acad = _is_pass_fail_course(course)
            group_weights = {
                str(g.get("id")): float(g.get("group_weight") or 0.0)
                for g in groups
                if g.get("id") is not None
            }
            weights["courses"][course_id] = {
                "name": course_name,
                "category": "non_academic" if non_acad else "academic",
                "units": 0.0 if non_acad else 3.0,
                "include_in_gpa": not non_acad,
                "hidden": non_acad,
                "use_custom_weights": False,
                "group_weights": group_weights,
            }
            changed = True
            new_courses.append(f"{course_name} (id={course_id}, units={0.0 if non_acad else 3.0})")
        else:
            entry = weights["courses"][course_id]
            if "units" not in entry:
                entry["units"] = 3.0
                changed = True
            if "include_in_gpa" not in entry:
                entry["include_in_gpa"] = True
                changed = True
            if "use_custom_weights" not in entry:
                entry["use_custom_weights"] = False
                changed = True
            gw = entry.setdefault("group_weights", {})
            for g in groups:
                gid = str(g.get("id", ""))
                g_name = g.get("name") or "Assignments"
                if gid and gid not in gw and g_name not in gw:
                    gw[gid] = float(g.get("group_weight") or 0.0)
                    changed = True
    return changed, new_courses


def split_course_name(raw_name: str, course_code: str = "") -> tuple[str, str]:
    name = (raw_name or "").strip()
    explicit_code = (course_code or "").strip()
    if explicit_code and name.lower().startswith(explicit_code.lower()):
        remainder = re.sub(r"^[\s·:\-–—]+", "", name[len(explicit_code) :]).strip()
        if remainder:
            return explicit_code, remainder
    delimited = re.match(
        r"^([A-Za-z]{1,6}[\s.-]?\d{1,4}[A-Za-z0-9.-]*|\d{1,3}\.\d{1,4}[A-Za-z0-9.-]*)\s*(?:[·:\-–—]\s*|\s+)(.+)$",
        name,
    )
    if delimited:
        return delimited.group(1).strip(), delimited.group(2).strip()
    return "", name


def extract_group_and_assignments(
    raw_groups: list[dict],
    submissions: list[dict],
) -> tuple[list[dict], list[dict]]:
    submissions_by_id = {
        str(submission.get("assignment_id")): submission
        for submission in submissions
        if submission.get("assignment_id") is not None
    }
    normalized_groups = []
    assignments_out = []

    for index, group in enumerate(raw_groups):
        group_id = str(group.get("id") if group.get("id") is not None else f"group-{index}")
        rules = group.get("rules") or {}
        drop_lowest = max(0, int(group.get("drop_lowest") or 0))
        drop_highest = max(0, int(group.get("drop_highest") or 0))
        never_drop = list(group.get("never_drop") or [])
        if isinstance(rules, list):
            for rule in rules:
                if not isinstance(rule, dict):
                    continue
                rule_type = rule.get("rule_type") or rule.get("type")
                value = max(0, int(rule.get("value") or 0))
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
            drop_lowest = max(drop_lowest, int(rules.get("drop_lowest") or 0))
            drop_highest = max(drop_highest, int(rules.get("drop_highest") or 0))
            never_drop.extend(rules.get("never_drop") or [])

        never_drop_ids = [
            str(item.get("assignment_id") if isinstance(item, dict) else item)
            for item in never_drop
            if (item.get("assignment_id") if isinstance(item, dict) else item) is not None
        ]
        normalized_groups.append(
            {
                "id": group_id,
                "name": group.get("name") or "Assignments",
                "weight": float(group.get("group_weight") or 0.0),
                "drop_lowest": drop_lowest,
                "drop_highest": drop_highest,
                "never_drop": never_drop_ids,
            }
        )

        for assignment in group.get("assignments") or []:
            if not isinstance(assignment, dict):
                continue
            if (
                assignment.get("published") is False
                or assignment.get("omit_from_final_grade")
                or assignment.get("grading_type") == "not_graded"
            ):
                continue
            assignment_id = assignment.get("id")
            if assignment_id is None:
                continue
            raw_possible = assignment.get("points_possible")
            if raw_possible is None:
                continue
            points_possible = float(raw_possible)
            if points_possible <= 0:
                continue
            assignment_id_str = str(assignment_id)
            submission = submissions_by_id.get(assignment_id_str, {})
            if submission.get("excused"):
                continue
            raw_score = submission.get("score")
            score = float(raw_score) if raw_score is not None else None
            workflow_state = str(submission.get("workflow_state") or "")
            submitted = bool(
                score is not None
                or submission.get("submitted_at")
                or workflow_state in {"submitted", "graded", "pending_review"}
            )
            assignments_out.append(
                {
                    "id": assignment_id_str,
                    "group_id": group_id,
                    "name": assignment.get("name") or "Untitled assignment",
                    "points_possible": points_possible,
                    "score": score,
                    "submitted": submitted,
                    "due_at": assignment.get("due_at"),
                    "html_url": assignment.get("html_url") or "",
                }
            )
    return normalized_groups, assignments_out


def apply_custom_weights(
    course_id: str,
    groups: list[dict],
    records: list[dict],
    custom_group_weights: dict[str, float],
) -> list[dict]:
    """Override group weights from weights.json (keyed by group ID or name).

    When a course defines Formative / Summative weights in weights.json but Canvas
    lumps all items into a single 0%-weight group, partition un-weighted assignments
    into virtual Formative and Summative groups by title prefix.
    """
    groups_by_id = {g["id"]: g for g in groups}
    fa_key = next(
        (k for k in custom_group_weights if re.match(r"^\s*formative", k, re.I)),
        None,
    )
    sa_key = next(
        (k for k in custom_group_weights if re.match(r"^\s*summative", k, re.I)),
        None,
    )
    for grp in groups:
        matched_key = (
            grp["id"]
            if grp["id"] in custom_group_weights
            else (grp["name"] if grp["name"] in custom_group_weights else None)
        )
        if matched_key is not None and (
            float(custom_group_weights[matched_key]) > 0 or not (fa_key or sa_key)
        ):
            grp["weight"] = float(custom_group_weights[matched_key])
        else:
            grp["weight"] = 0.0

    virtual_groups: dict[str, dict] = {}
    for rec in records:
        grp = groups_by_id.get(rec["group_id"])
        if grp and grp["weight"] > 0:
            continue
        if fa_key and re.match(r"^\s*(FA(?:\s*\d|\b)|Formative)", rec["name"], re.I):
            v_id = f"{course_id}:virtual-fa"
            rec["group_id"] = v_id
            virtual_groups.setdefault(
                v_id,
                {
                    "id": v_id,
                    "name": fa_key,
                    "weight": float(custom_group_weights[fa_key]),
                    "drop_lowest": 0,
                    "drop_highest": 0,
                    "never_drop": [],
                },
            )
        elif sa_key and re.match(r"^\s*(SA(?:\s*\d|\b)|Summative)", rec["name"], re.I):
            v_id = f"{course_id}:virtual-sa"
            rec["group_id"] = v_id
            virtual_groups.setdefault(
                v_id,
                {
                    "id": v_id,
                    "name": sa_key,
                    "weight": float(custom_group_weights[sa_key]),
                    "drop_lowest": 0,
                    "drop_highest": 0,
                    "never_drop": [],
                },
            )
    if virtual_groups:
        used_group_ids = {rec["group_id"] for rec in records}
        return [g for g in groups if g["id"] in used_group_ids] + list(
            virtual_groups.values()
        )
    return groups


def compute_course_percent(
    groups: list[dict],
    records: list[dict],
    weighted_groups: bool,
) -> float | None:
    """Compute current course percentage in Python for parity verification against Canvas."""
    group_map = {g["id"]: g for g in groups}
    by_group: dict[str, list[dict]] = {}
    for rec in records:
        if rec["score"] is not None:
            by_group.setdefault(rec["group_id"], []).append(rec)

    parts: list[tuple[float, float, float, float]] = []
    for gid, items in by_group.items():
        grp = group_map.get(gid) or {
            "weight": 0.0,
            "drop_lowest": 0,
            "drop_highest": 0,
            "never_drop": [],
        }
        never_drop = set(grp.get("never_drop") or [])
        droppable = sorted(
            [i for i in items if i["id"] not in never_drop],
            key=lambda i: (i["score"] / i["points_possible"]) if i["points_possible"] > 0 else 0.0,
        )
        max_drop = max(0, len(items) - 1)
        n_low = min(grp.get("drop_lowest", 0), len(droppable), max_drop)
        n_high = min(grp.get("drop_highest", 0), len(droppable) - n_low, max_drop - n_low)
        dropped_ids = {i["id"] for i in droppable[:n_low]}
        if n_high > 0:
            dropped_ids.update(i["id"] for i in droppable[-n_high:])
        kept = [i for i in items if i["id"] not in dropped_ids]
        possible = sum(i["points_possible"] for i in kept)
        if possible <= 0:
            continue
        earned = sum(i["score"] for i in kept)
        parts.append(((earned / possible) * 100.0, float(grp.get("weight") or 0.0), earned, possible))

    if not parts:
        return None
    if weighted_groups:
        weighted = [p for p in parts if p[1] > 0]
        total_w = sum(p[1] for p in weighted)
        return (sum(p[0] * p[1] for p in weighted) / total_w) if total_w else None
    total_possible = sum(p[3] for p in parts)
    return (sum(p[2] for p in parts) / total_possible) * 100.0 if total_possible else None


def warn_canvas_score_drift(
    course: dict,
    computed_pct: float | None,
    use_custom: bool,
) -> None:
    """Warn if our computed percentage drifts from Canvas's reported computed_current_score."""
    if use_custom or computed_pct is None or course.get("hide_final_grades"):
        return
    for enrollment in course.get("enrollments") or []:
        if enrollment.get("type") not in {"student", "StudentEnrollment", None}:
            continue
        canvas_score = enrollment.get("computed_current_score")
        if canvas_score is None:
            continue
        try:
            canvas_float = float(canvas_score)
        except (TypeError, ValueError):
            continue
        if abs(computed_pct - canvas_float) > 0.15:
            name = course.get("name") or f"Course {course.get('id')}"
            print(
                f"Warning: {name} computed {computed_pct:.2f}% vs Canvas {canvas_float:.2f}%.",
                file=sys.stderr,
            )
        break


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
        units = max(0.0, float(config.get("units", 3.0)))
        include_in_gpa = bool(config.get("include_in_gpa", True))
        use_custom = bool(config.get("use_custom_weights", False))
        custom_group_weights = config.get("group_weights") or {}

        groups, records = extract_group_and_assignments(
            course.get("assignment_groups") or [],
            course.get("submissions") or [],
        )
        if use_custom:
            groups = apply_custom_weights(course_id, groups, records, custom_group_weights)

        weighted_groups = use_custom or bool(course.get("apply_assignment_group_weights"))
        computed_pct = compute_course_percent(groups, records, weighted_groups)
        warn_canvas_score_drift(course, computed_pct, use_custom)

        term_obj = course.get("term") if isinstance(course.get("term"), dict) else {}
        term_name = (term_obj.get("name") or "").strip() or "Other"
        term_start = (term_obj.get("start_at") or "").strip() or None
        full_name = course.get("name") or f"Course {course_id}"
        code, title = split_course_name(full_name, course.get("course_code") or "")

        payload_courses.append(
            {
                "id": course_id,
                "code": code,
                "title": title,
                "name": full_name,
                "term": term_name,
                "term_start": term_start,
                "category": config.get("category", "academic" if include_in_gpa else "non_academic"),
                "hidden": bool(config.get("hidden", not include_in_gpa)),
                "units": units,
                "include_in_gpa": include_in_gpa,
                "weighted_groups": weighted_groups,
                "groups": groups,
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
def build_html(payload: dict, template_path: Path = TEMPLATE_PATH) -> str:
    if not template_path.exists():
        raise RuntimeError(f"Missing HTML template: {template_path}")
    template = template_path.read_text(encoding="utf-8")
    if "__GRADE_DATA__" not in template:
        raise RuntimeError("template.html is missing the __GRADE_DATA__ placeholder.")
    data_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    data_json = (
        data_json.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    return template.replace("__GRADE_DATA__", data_json, 1)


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
        changed, new_courses = ensure_course_entries(weights, courses)
        if changed:
            write_text_atomically(
                WEIGHTS_PATH,
                json.dumps(weights, indent=2, ensure_ascii=False) + "\n",
            )
        if new_courses:
            print(
                "Warning: Added new courses to weights.json with default units (review before committing):",
                file=sys.stderr,
            )
            for item in new_courses:
                print(f"  - {item}", file=sys.stderr)
        now = datetime.datetime.now(datetime.timezone.utc)
        payload = build_payload(courses, weights, token_expires, now)
        write_text_atomically(OUTPUT_PATH, build_html(payload))
    except (RuntimeError, OSError) as error:
        print(f"Canvas grade sync failed: {error}", file=sys.stderr)
        return 1
    print(f"Built {OUTPUT_PATH.relative_to(PROJECT_ROOT)} for {len(courses)} courses.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

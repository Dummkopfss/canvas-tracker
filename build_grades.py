import datetime
import email.utils
import http.client
import json
import math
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
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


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


def _is_throttled_403(headers: http.client.HTTPMessage | dict, detail: str) -> bool:
    remaining_raw = headers.get("X-Rate-Limit-Remaining")
    if remaining_raw is not None:
        try:
            if float(remaining_raw) <= 0.0:
                return True
        except ValueError:
            pass
    return "rate limit exceeded" in detail.lower()


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp,
        code: int,
        msg: str,
        headers,
        newurl: str,
    ) -> urllib.request.Request | None:
        target = urllib.parse.urlsplit(newurl)
        origin = urllib.parse.urlsplit(req.full_url)
        if target.scheme.lower() != "https" or not target.netloc:
            raise urllib.error.HTTPError(
                req.full_url, code, "Refusing non-HTTPS redirect", headers, fp
            )
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None and target.netloc.lower() != origin.netloc.lower():
            for hdr in list(new_req.headers):
                if hdr.lower() == "authorization":
                    del new_req.headers[hdr]
            for hdr in list(new_req.unredirected_hdrs):
                if hdr.lower() == "authorization":
                    del new_req.unredirected_hdrs[hdr]
        return new_req


_SAFE_OPENER = urllib.request.build_opener(_SafeRedirectHandler)


def _parse_next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None
    i = 0
    n = len(link_header)
    while i < n:
        while i < n and link_header[i] in " \t,":
            i += 1
        if i >= n or link_header[i] != "<":
            break
        end_url = link_header.find(">", i + 1)
        if end_url == -1:
            break
        candidate_url = link_header[i + 1 : end_url]
        i = end_url + 1
        in_quotes = False
        escaped = False
        seg_start = i
        while i < n:
            ch = link_header[i]
            if in_quotes:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_quotes = False
            else:
                if ch == '"':
                    in_quotes = True
                elif ch == ",":
                    break
            i += 1
        params_str = link_header[seg_start:i]
        # Split params_str on ';' outside quotes.
        params: list[str] = []
        p_start = 0
        p_in_quotes = False
        p_escaped = False
        for j, ch in enumerate(params_str):
            if p_in_quotes:
                if p_escaped:
                    p_escaped = False
                elif ch == "\\":
                    p_escaped = True
                elif ch == '"':
                    p_in_quotes = False
            else:
                if ch == '"':
                    p_in_quotes = True
                elif ch == ";":
                    params.append(params_str[p_start:j])
                    p_start = j + 1
        params.append(params_str[p_start:])
        for param in params:
            match = re.match(r'^\s*rel\s*=\s*(?:"([^"]*)"|([^\s;,]+))\s*$', param, re.I)
            if match:
                rels = (match.group(1) or match.group(2) or "").lower().split()
                if "next" in rels:
                    return candidate_url
        i += 1
    return None


def _redact(text: str, token: str) -> str:
    return text.replace(token, "[REDACTED]") if token else text


def api_get(url: str, token: str) -> tuple[object, str | None]:
    safe_url = _redact(url, token)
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
            with _SAFE_OPENER.open(request, timeout=REQUEST_TIMEOUT) as response:
                _pace_rate_limit(response.headers)
                payload = json.loads(response.read().decode("utf-8"))
                return payload, response.headers.get("Link")
        except urllib.error.HTTPError as error:
            headers = error.headers if error.headers is not None else {}
            detail = _redact(error.read().decode("utf-8", errors="replace"), token)
            is_retryable = error.code in {429, 502, 503, 504} or (
                error.code == 403 and _is_throttled_403(headers, detail)
            )
            if is_retryable and attempt < MAX_RATE_LIMIT_RETRIES:
                retry_after = headers.get("Retry-After", "")
                try:
                    parsed_delay = float(retry_after)
                    if not math.isfinite(parsed_delay):
                        raise ValueError("non-finite Retry-After")
                    delay = max(0.0, parsed_delay)
                except ValueError:
                    try:
                        retry_date = email.utils.parsedate_to_datetime(retry_after)
                        if retry_date.tzinfo is None:
                            retry_date = retry_date.replace(tzinfo=datetime.timezone.utc)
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
            safe_error = _redact(str(error), token)
            raise RuntimeError(f"Canvas request failed for {safe_url}: {safe_error}") from error
    raise RuntimeError(f"Canvas rate limit retries exhausted for {safe_url}")


def fetch_pages(url: str, token: str) -> list[dict]:
    origin = urllib.parse.urlsplit(url)
    if origin.scheme != "https" or not origin.netloc:
        raise RuntimeError("Canvas pagination requires an HTTPS URL.")
    items = []
    visited = set()
    while url:
        safe_url = _redact(url, token)
        if url in visited:
            raise RuntimeError(f"Canvas pagination loop detected at {safe_url}")
        visited.add(url)
        payload, link_header = api_get(url, token)
        if not isinstance(payload, list) or any(
            not isinstance(item, dict) for item in payload
        ):
            raise RuntimeError(f"Canvas returned an unexpected list payload for {safe_url}")
        items.extend(payload)
        next_link = _parse_next_link(link_header)
        if next_link:
            next_url = urllib.parse.urljoin(url, next_link)
            next_origin = urllib.parse.urlsplit(next_url)
            if next_origin.scheme != "https" or next_origin.netloc != origin.netloc:
                safe_next = _redact(next_url, token)
                raise RuntimeError(f"Canvas returned an unsafe pagination URL: {safe_next}")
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
        if course.get("id") is not None
        and not course.get("access_restricted_by_date")
        and course.get("workflow_state") not in {"deleted", "completed"}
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
        encoded_id = urllib.parse.quote(str(course_id), safe="")
        groups_url = (
            f"{base_url}/api/v1/courses/{encoded_id}/assignment_groups?"
            f"{group_query}"
        )
        submissions_url = (
            f"{base_url}/api/v1/courses/{encoded_id}/students/submissions?"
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


def _is_finite_number(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _nonneg_int(value: object) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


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
    seen_mins: set[float] = set()
    for item in data["scale"]:
        if (
            not isinstance(item, dict)
            or not _is_finite_number(item.get("minimum"))
            or not isinstance(item.get("letter"), str)
            or not item["letter"].strip()
            or not _is_finite_number(item.get("qpa"))
        ):
            raise RuntimeError("Each grade scale row needs finite minimum, non-empty letter, and finite qpa.")
        min_val = float(item["minimum"])
        if min_val in seen_mins:
            raise RuntimeError(f"Duplicate grade scale minimum: {min_val}.")
        seen_mins.add(min_val)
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
            not _is_finite_number(entry["units"]) or entry["units"] < 0
        ):
            raise RuntimeError(f"Course '{course_id}' units must be a finite number >= 0.")
        gw = entry.get("group_weights")
        if gw is not None:
            if not isinstance(gw, dict):
                raise RuntimeError(f"Course '{course_id}' group_weights must be an object.")
            for grp_key, val in gw.items():
                if not _is_finite_number(val) or val < 0:
                    raise RuntimeError(
                        f"Course '{course_id}' group weight '{grp_key}' must be a finite number >= 0."
                    )
    return data


def _is_pass_fail_course(course: dict) -> bool:
    grading_types = [
        a.get("grading_type")
        for g in course.get("assignment_groups") or []
        for a in g.get("assignments") or []
        if a.get("published") is not False and not a.get("omit_from_final_grade") and a.get("grading_type")
    ]
    return bool(grading_types) and all(
        gt in {"pass_fail", "not_graded"} for gt in grading_types
    )


def ensure_course_entries(weights: dict, courses: list[dict]) -> tuple[bool, list[str]]:
    changed = False
    new_courses: list[str] = []
    for course in courses:
        raw_course_id = course.get("id")
        if raw_course_id is None:
            continue
        course_id = str(raw_course_id)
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
            is_non_acad = entry.get("category") == "non_academic" or bool(entry.get("hidden"))
            if "units" not in entry:
                entry["units"] = 0.0 if is_non_acad else 3.0
                changed = True
            if "include_in_gpa" not in entry:
                entry["include_in_gpa"] = not is_non_acad
                changed = True
            if "use_custom_weights" not in entry:
                entry["use_custom_weights"] = False
                changed = True
            gw = entry.get("group_weights")
            if gw is None:
                gw = {}
                entry["group_weights"] = gw
                changed = True
            for g in groups:
                raw_gid = g.get("id")
                gid = "" if raw_gid is None else str(raw_gid)
                g_name = g.get("name") or "Assignments"
                if gid and gid not in gw and g_name not in gw:
                    gw[gid] = float(g.get("group_weight") or 0.0)
                    changed = True
    return changed, new_courses


def split_course_name(raw_name: str, course_code: str = "") -> tuple[str, str]:
    name = (raw_name or "").strip()
    explicit_code = (course_code or "").strip()
    if explicit_code:
        matched = re.match(
            rf"^{re.escape(explicit_code)}[\s·:\-–—]+(.+)$",
            name,
            re.IGNORECASE,
        )
        if matched and matched.group(1).strip():
            return explicit_code, matched.group(1).strip()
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
        drop_lowest = _nonneg_int(group.get("drop_lowest"))
        drop_highest = _nonneg_int(group.get("drop_highest"))
        never_drop = list(group.get("never_drop") or [])
        if isinstance(rules, list):
            for rule in rules:
                if not isinstance(rule, dict):
                    continue
                rule_type = rule.get("rule_type") or rule.get("type")
                value = _nonneg_int(rule.get("value"))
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
            drop_lowest = max(drop_lowest, _nonneg_int(rules.get("drop_lowest")))
            drop_highest = max(drop_highest, _nonneg_int(rules.get("drop_highest")))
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
            if raw_possible is None or isinstance(raw_possible, bool):
                continue
            try:
                points_possible = float(raw_possible)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(points_possible) or points_possible <= 0:
                continue
            assignment_id_str = str(assignment_id)
            submission = submissions_by_id.get(assignment_id_str, {})
            if submission.get("excused"):
                continue
            raw_score = submission.get("score")
            if raw_score is None or isinstance(raw_score, bool):
                score = None
            else:
                try:
                    parsed_score = float(raw_score)
                except (TypeError, ValueError):
                    parsed_score = None
                score = parsed_score if parsed_score is not None and math.isfinite(parsed_score) else None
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
                    "missing": bool(submission.get("missing")),
                    "late": bool(submission.get("late")),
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
    # Splits a 0%-weight group into virtual FA/SA groups by title prefix when weights.json defines them.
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
        if fa_key and re.match(r"^\s*(?:FA(?=\s*\d|\b|_)|Formative\b)", rec["name"], re.I):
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
        elif sa_key and re.match(r"^\s*(?:SA(?=\s*\d|\b|_)|Summative\b)", rec["name"], re.I):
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
    result_groups = (
        [g for g in groups if g["id"] in {rec["group_id"] for rec in records}]
        + list(virtual_groups.values())
        if virtual_groups
        else groups
    )
    weight_by_id = {g["id"]: g["weight"] for g in result_groups}
    unmatched = [
        rec["name"]
        for rec in records
        if rec["score"] is not None and weight_by_id.get(rec["group_id"], 0.0) <= 0.0
    ]
    if unmatched:
        print(
            f"Warning: Course {course_id} has {len(unmatched)} graded item(s) in 0%-weight group(s): "
            f"{', '.join(unmatched[:5])}{'...' if len(unmatched) > 5 else ''}",
            file=sys.stderr,
        )
    return result_groups


def compute_course_percent(
    groups: list[dict],
    records: list[dict],
    weighted_groups: bool,
) -> float | None:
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
        never_drop = {str(x) for x in (grp.get("never_drop") or [])}
        droppable = sorted(
            [i for i in items if str(i["id"]) not in never_drop],
            key=lambda i: (
                (i["score"] / i["points_possible"]) if i["points_possible"] > 0 else 0.0,
                -i["points_possible"],
                str(i["id"]),
            ),
        )
        max_drop = max(0, len(items) - 1)
        n_low = min(_nonneg_int(grp.get("drop_lowest")), len(droppable), max_drop)
        n_high = min(_nonneg_int(grp.get("drop_highest")), len(droppable) - n_low, max_drop - n_low)
        dropped_ids = {str(i["id"]) for i in droppable[:n_low]}
        if n_high > 0:
            dropped_ids.update(str(i["id"]) for i in droppable[-n_high:])
        kept = [i for i in items if str(i["id"]) not in dropped_ids]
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
) -> float | None:
    if use_custom or computed_pct is None or course.get("hide_final_grades"):
        return None
    for enrollment in course.get("enrollments") or []:
        if enrollment.get("type") not in {"student", "StudentEnrollment", None}:
            continue
        if enrollment.get("enrollment_state") not in {None, "active"}:
            continue
        canvas_score = enrollment.get("computed_current_score")
        if canvas_score is None or isinstance(canvas_score, bool):
            continue
        try:
            canvas_float = float(canvas_score)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(canvas_float):
            continue
        if abs(computed_pct - canvas_float) > 0.15:
            name = course.get("name") or f"Course {course.get('id')}"
            print(
                f"Warning: {name} computed {computed_pct:.2f}% vs Canvas {canvas_float:.2f}%.",
                file=sys.stderr,
            )
        return canvas_float
    return None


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
        canvas_score = warn_canvas_score_drift(course, computed_pct, use_custom)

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
                "canvas_score": canvas_score,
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
    data_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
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
    parsed_base = urllib.parse.urlsplit(base_url)
    if (
        parsed_base.scheme != "https"
        or not parsed_base.netloc
        or parsed_base.query
        or parsed_base.fragment
    ):
        print("CANVAS_BASE_URL must be a valid https:// URL without query or fragment.", file=sys.stderr)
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
    except (RuntimeError, OSError, ValueError) as error:
        print(f"Canvas grade sync failed: {error}", file=sys.stderr)
        return 1
    print(f"Built {OUTPUT_PATH.relative_to(PROJECT_ROOT)} for {len(courses)} courses.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

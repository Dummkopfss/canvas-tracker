import email.message
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import build_grades


def extract_js_module(template_path: Path) -> str:
    html = template_path.read_text(encoding="utf-8")
    scripts = re.findall(r"<script(?![^>]*application/json)[^>]*>(.*?)</script>", html, re.S)
    assert scripts, "No executable <script> block found in template.html"
    return scripts[-1]


class TestPythonGradePipeline(unittest.TestCase):
    def test_split_course_name(self) -> None:
        self.assertEqual(
            build_grades.split_course_name("18.03 Differential Equations"),
            ("18.03", "Differential Equations"),
        )
        self.assertEqual(
            build_grades.split_course_name("CS 101 · Intro to CS", "CS 101"),
            ("CS 101", "Intro to CS"),
        )
        self.assertEqual(
            build_grades.split_course_name("CALCULUS 1"),
            ("", "CALCULUS 1"),
        )

    def test_omit_not_graded_and_excused_skipped(self) -> None:
        raw_groups = [
            {
                "id": 10,
                "name": "Quizzes",
                "group_weight": 100,
                "assignments": [
                    {"id": 1, "name": "Quiz 1", "points_possible": 10, "published": True},
                    {
                        "id": 2,
                        "name": "Practice Quiz",
                        "points_possible": 10,
                        "published": True,
                        "omit_from_final_grade": True,
                    },
                    {"id": 3, "name": "Excused Quiz", "points_possible": 10, "published": True},
                    {
                        "id": 4,
                        "name": "Ungraded Survey",
                        "points_possible": 5,
                        "published": True,
                        "grading_type": "not_graded",
                    },
                ],
            }
        ]
        submissions = [
            {"assignment_id": 1, "score": 8},
            {"assignment_id": 2, "score": 0},
            {"assignment_id": 3, "score": 0, "excused": True},
        ]
        _, records = build_grades.extract_group_and_assignments(raw_groups, submissions)
        self.assertEqual([r["id"] for r in records], ["1"])

    def test_custom_weights_virtual_fa_sa_partition(self) -> None:
        groups = [
            {
                "id": "g1",
                "name": "Assignments",
                "weight": 0.0,
                "drop_lowest": 0,
                "drop_highest": 0,
                "never_drop": [],
            }
        ]
        records = [
            {"id": "a1", "group_id": "g1", "name": "FA1: Lab", "points_possible": 100, "score": 80},
            {"id": "a2", "group_id": "g1", "name": "SA1: Exam", "points_possible": 50, "score": 45},
        ]
        out_groups = build_grades.apply_custom_weights(
            "c1",
            groups,
            records,
            {"Formative Assessment": 60.0, "Summative Assessment": 40.0},
        )
        self.assertEqual(len(out_groups), 2)
        pct = build_grades.compute_course_percent(out_groups, records, weighted_groups=True)
        self.assertAlmostEqual(pct, 84.0)

    def test_load_weights_rejects_negative_and_legacy_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_neg = Path(tmp) / "neg.json"
            bad_neg.write_text(
                json.dumps(
                    {
                        "scale": build_grades.DEFAULT_SCALE,
                        "courses": {"1": {"units": 3, "group_weights": {"10": -5}}},
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError):
                build_grades.load_weights(bad_neg)

            bad_legacy = Path(tmp) / "legacy.json"
            bad_legacy.write_text(
                json.dumps(
                    {
                        "scale": build_grades.DEFAULT_SCALE,
                        "courses": {"1": {"weight": 3, "include_in_qpa": True}},
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError):
                build_grades.load_weights(bad_legacy)

    def test_403_permission_does_not_retry_while_403_throttle_retries(self) -> None:
        hdrs = email.message.Message()
        hdrs["X-Rate-Limit-Remaining"] = "450.0"
        perm_err = urllib.error.HTTPError(
            "https://canvas.example/api/v1/courses",
            403,
            "Forbidden",
            hdrs,
            io.BytesIO(b'{"errors":[{"message":"user not authorized"}]}'),
        )
        self.addCleanup(perm_err.close)
        with mock.patch.object(
            build_grades._SAFE_OPENER, "open", side_effect=perm_err
        ) as m_open, mock.patch("time.sleep") as m_sleep:
            with self.assertRaises(RuntimeError):
                build_grades.api_get("https://canvas.example/api/v1/courses", "secret-tok")
            self.assertEqual(m_open.call_count, 1)
            m_sleep.assert_not_called()

        throttle_hdrs = email.message.Message()
        throttle_hdrs["X-Rate-Limit-Remaining"] = "0"
        throttle_err = urllib.error.HTTPError(
            "https://canvas.example/api/v1/courses",
            403,
            "Forbidden",
            throttle_hdrs,
            io.BytesIO(b"Rate Limit Exceeded"),
        )
        self.addCleanup(throttle_err.close)

        class _OkResp:
            headers = email.message.Message()

            def read(self) -> bytes:
                return b"[]"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with mock.patch.object(
            build_grades._SAFE_OPENER, "open", side_effect=[throttle_err, _OkResp()]
        ) as m_open, mock.patch("time.sleep") as m_sleep:
            data, _ = build_grades.api_get("https://canvas.example/api/v1/courses", "secret-tok")
            self.assertEqual(data, [])
            self.assertEqual(m_open.call_count, 2)
            m_sleep.assert_called_once()

    def test_extract_skips_bool_and_nonfinite_scores(self) -> None:
        raw_groups = [
            {
                "id": 10,
                "name": "Quizzes",
                "group_weight": 100,
                "assignments": [
                    {"id": 1, "name": "Bad Possible", "points_possible": True, "published": True},
                    {"id": 2, "name": "Inf Possible", "points_possible": float("inf"), "published": True},
                    {"id": 3, "name": "NaN Score", "points_possible": 10, "published": True},
                    {"id": 4, "name": "Bool Score", "points_possible": 10, "published": True},
                ],
            }
        ]
        submissions = [
            {"assignment_id": 3, "score": float("nan")},
            {"assignment_id": 4, "score": True},
        ]
        _, records = build_grades.extract_group_and_assignments(raw_groups, submissions)
        self.assertEqual([r["id"] for r in records], ["3", "4"])
        self.assertIsNone(records[0]["score"])
        self.assertIsNone(records[1]["score"])

    def test_ensure_course_entries_respects_non_academic_default(self) -> None:
        weights = {
            "scale": build_grades.DEFAULT_SCALE,
            "courses": {
                "101": {"name": "NSTP 1", "category": "non_academic", "hidden": True, "units": 0}
            },
        }
        changed, _ = build_grades.ensure_course_entries(weights, [{"id": 101, "name": "NSTP 1"}])
        self.assertTrue(changed)
        self.assertFalse(weights["courses"]["101"]["include_in_gpa"])

    def test_build_html_escapes_script_breakout(self) -> None:
        html = build_grades.build_html(
            {
                "courses": [{"name": "</script><script>alert(1)</script>"}],
                "scale": build_grades.DEFAULT_SCALE,
                "scale_label": "GPA",
                "token_expires": "",
                "generated_at": "2026-12-16T00:00:00Z",
            }
        )
        self.assertNotIn("</script><script>alert(1)", html)
        self.assertIn("\\u003c/script\\u003e", html)
        with self.assertRaises(ValueError):
            build_grades.build_html(
                {
                    "courses": [{"score": float("nan")}],
                    "scale": build_grades.DEFAULT_SCALE,
                    "scale_label": "GPA",
                    "token_expires": "",
                    "generated_at": "2026-12-16T00:00:00Z",
                }
            )

    def test_load_env_matching_quotes_and_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                'TEST_NESTED="\'keep\'"\nTEST_UNMATCH=abc\'\nexport TEST_EXP="ok"\n=ignored\n',
                encoding="utf-8",
            )
            with mock.patch.dict("os.environ", {}, clear=True):
                build_grades.load_env(env_file)
                self.assertEqual(os.environ.get("TEST_NESTED"), "'keep'")
                self.assertEqual(os.environ.get("TEST_UNMATCH"), "abc'")
                self.assertEqual(os.environ.get("TEST_EXP"), "ok")

    def test_split_course_name_requires_delimiter(self) -> None:
        self.assertEqual(
            build_grades.split_course_name("MATHEMATICS 101", "MATH"),
            ("", "MATHEMATICS 101"),
        )

    def test_ensure_course_entries_handles_null_group_weights_and_non_acad_units(self) -> None:
        weights = {
            "scale": build_grades.DEFAULT_SCALE,
            "courses": {
                "102": {"name": "PE 1", "category": "non_academic", "hidden": True, "group_weights": None}
            },
        }
        changed, _ = build_grades.ensure_course_entries(
            weights,
            [{"id": 102, "name": "PE 1", "assignment_groups": [{"id": 5, "name": "Tasks", "group_weight": 100}]}],
        )
        self.assertTrue(changed)
        self.assertEqual(weights["courses"]["102"]["units"], 0.0)
        self.assertEqual(weights["courses"]["102"]["group_weights"], {"5": 100.0})

    def test_load_weights_rejects_bool_nan_and_duplicate_minimum(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for bad in [
                {"scale": [{"minimum": True, "letter": "A", "qpa": 4.0}], "courses": {}},
                {"scale": build_grades.DEFAULT_SCALE, "courses": {"1": {"units": float("nan")}}},
                {
                    "scale": [
                        {"minimum": 90.0, "letter": "A", "qpa": 4.0},
                        {"minimum": 90.0, "letter": "A-", "qpa": 3.7},
                    ],
                    "courses": {},
                },
            ]:
                p = Path(tmp) / "bad.json"
                p.write_text(json.dumps(bad), encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    build_grades.load_weights(p)

    def test_drop_tie_break_and_custom_weight_underscore_and_warning(self) -> None:
        groups = [{"id": "g1", "weight": 100, "drop_lowest": 1, "drop_highest": 0, "never_drop": []}]
        records = [
            {"id": "a1", "group_id": "g1", "points_possible": 10, "score": 0},
            {"id": "a2", "group_id": "g1", "points_possible": 100, "score": 0},
            {"id": "a3", "group_id": "g1", "points_possible": 100, "score": 100},
        ]
        self.assertAlmostEqual(
            build_grades.compute_course_percent(groups, records, weighted_groups=True),
            10000 / 110,
        )
        custom_groups = [{"id": "g1", "name": "Assignments", "weight": 0.0, "drop_lowest": 0, "drop_highest": 0, "never_drop": []}]
        custom_records = [
            {"id": "a1", "group_id": "g1", "name": "FA_1: Lab", "points_possible": 100, "score": 80},
            {"id": "a2", "group_id": "g1", "name": "SA_1: Exam", "points_possible": 100, "score": 90},
            {"id": "a3", "group_id": "g1", "name": "Bonus Quiz", "points_possible": 10, "score": 10},
        ]
        stderr_buf = io.StringIO()
        with mock.patch("sys.stderr", stderr_buf):
            build_grades.apply_custom_weights(
                "c1",
                custom_groups,
                custom_records,
                {"Formative Assessment": 50.0, "Summative Assessment": 50.0},
            )
        self.assertIn("Bonus Quiz", stderr_buf.getvalue())

    def test_api_get_retries_5xx_missing_headers_and_retry_after_edge_cases(self) -> None:
        class _OkResp:
            headers = email.message.Message()

            def read(self) -> bytes:
                return b'[{"ok": true}]'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        for code in (502, 503, 504):
            err = urllib.error.HTTPError(
                "https://canvas.example/api/v1/courses",
                code,
                "Bad Gateway",
                None,
                io.BytesIO(b"upstream error"),
            )
            self.addCleanup(err.close)
            with mock.patch.object(
                build_grades._SAFE_OPENER, "open", side_effect=[err, _OkResp()]
            ) as m_open, mock.patch("time.sleep") as m_sleep:
                data, _ = build_grades.api_get("https://canvas.example/api/v1/courses", "tok")
                self.assertEqual(data, [{"ok": True}])
                self.assertEqual(m_open.call_count, 2)
                m_sleep.assert_called_once()

        for raw_retry in ("nan", "inf", "not-a-date", "Wed, 21 Oct 2015 07:28:00"):
            hdrs = email.message.Message()
            hdrs["Retry-After"] = raw_retry
            err = urllib.error.HTTPError(
                "https://canvas.example/api/v1/courses",
                429,
                "Too Many Requests",
                hdrs,
                io.BytesIO(b"slow down"),
            )
            self.addCleanup(err.close)
            with mock.patch.object(
                build_grades._SAFE_OPENER, "open", side_effect=[err, _OkResp()]
            ), mock.patch("time.sleep") as m_sleep:
                build_grades.api_get("https://canvas.example/api/v1/courses", "tok")
                delay = m_sleep.call_args[0][0]
                self.assertGreaterEqual(delay, 0.0)
                self.assertLessEqual(delay, 30.0)

    def test_safe_redirect_handler_strips_auth_cross_host_and_blocks_http(self) -> None:
        handler = build_grades._SafeRedirectHandler()
        req = urllib.request.Request(
            "https://canvas.example/api/v1/courses",
            headers={"Authorization": "Bearer secret-tok", "Accept": "application/json"},
        )
        cross = handler.redirect_request(
            req, io.BytesIO(b""), 302, "Found", email.message.Message(), "https://cdn.other.example/data"
        )
        self.assertIsNotNone(cross)
        self.assertFalse(any(k.lower() == "authorization" for k in cross.headers))
        self.assertEqual(cross.headers.get("Accept"), "application/json")

        same = handler.redirect_request(
            req, io.BytesIO(b""), 302, "Found", email.message.Message(), "https://canvas.example/api/v2/courses"
        )
        self.assertIsNotNone(same)
        self.assertTrue(any(k.lower() == "authorization" for k in same.headers))

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            handler.redirect_request(
                req, io.BytesIO(b""), 302, "Found", email.message.Message(), "http://canvas.example/insecure"
            )
        ctx.exception.close()

    def test_fetch_pages_link_parsing_and_token_redaction(self) -> None:
        link_hdr = (
            '<https://canvas.example/api/v1/x?a=1,2>; title="see; rel=next"; rel="current", '
            '<https://canvas.example/api/v1/x?page=2&b=3,4>; rel="prefetch NEXT"'
        )
        self.assertEqual(
            build_grades._parse_next_link(link_hdr),
            "https://canvas.example/api/v1/x?page=2&b=3,4",
        )
        spoof_hdr = '<https://canvas.example/api/v1/x?bad=1>; title="see; rel=next"; rel="current"'
        self.assertIsNone(build_grades._parse_next_link(spoof_hdr))

        with mock.patch(
            "build_grades.api_get",
            side_effect=[
                ([{"id": 1}], '<https://canvas.example/api/v1/x?page=2>; rel="next"'),
                ([{"id": 2}], None),
            ],
        ):
            out = build_grades.fetch_pages("https://canvas.example/api/v1/x?page=1", "tok")
            self.assertEqual(out, [{"id": 1}, {"id": 2}])

        tok = "super-secret-token"
        with mock.patch(
            "build_grades.api_get",
            return_value=({"not": "a list"}, None),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                build_grades.fetch_pages(f"https://canvas.example/api/v1/x?access_token={tok}", tok)
            self.assertNotIn(tok, str(ctx.exception))
            self.assertIn("[REDACTED]", str(ctx.exception))

        with mock.patch(
            "build_grades.api_get",
            return_value=([], f'<https://canvas.example/api/v1/x?access_token={tok}>; rel="next"'),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                build_grades.fetch_pages(f"https://canvas.example/api/v1/x?access_token={tok}", tok)
            self.assertNotIn(tok, str(ctx.exception))
            self.assertIn("[REDACTED]", str(ctx.exception))

        with mock.patch(
            "build_grades.api_get",
            return_value=([], f'<https://evil.example/steal?access_token={tok}>; rel="next"'),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                build_grades.fetch_pages("https://canvas.example/api/v1/x", tok)
            self.assertNotIn(tok, str(ctx.exception))
            self.assertIn("[REDACTED]", str(ctx.exception))

        self.assertEqual(build_grades._redact("https://example.test", ""), "https://example.test")
        with mock.patch("build_grades.api_get", return_value=({"bad": True}, None)):
            with self.assertRaises(RuntimeError) as ctx:
                build_grades.fetch_pages("https://canvas.example/api/v1/x", "")
            self.assertNotIn("[REDACTED]", str(ctx.exception))
            self.assertIn("https://canvas.example/api/v1/x", str(ctx.exception))

    def test_extract_flags_and_invalid_drop_counts(self) -> None:
        raw_groups = [
            {
                "id": 1,
                "name": "HW",
                "group_weight": 50,
                "drop_lowest": -2,
                "drop_highest": True,
                "rules": [
                    {"rule_type": "drop_lowest", "value": "bad"},
                    {"rule_type": "drop_highest", "value": -5},
                ],
                "assignments": [
                    {"id": 11, "name": "HW1", "points_possible": 10, "published": True},
                    {"id": 12, "name": "HW2", "points_possible": 10, "published": True},
                ],
            },
            {
                "id": 2,
                "name": "Labs",
                "group_weight": 50,
                "rules": {"drop_lowest": False, "drop_highest": "nope"},
                "assignments": [],
            },
        ]
        submissions = [
            {"assignment_id": 11, "missing": True, "late": False},
            {"assignment_id": 12, "score": 8, "missing": False, "late": True},
        ]
        groups, records = build_grades.extract_group_and_assignments(raw_groups, submissions)
        self.assertEqual((groups[0]["drop_lowest"], groups[0]["drop_highest"]), (0, 0))
        self.assertEqual((groups[1]["drop_lowest"], groups[1]["drop_highest"]), (0, 0))
        self.assertEqual((records[0]["missing"], records[0]["late"]), (True, False))
        self.assertEqual((records[1]["missing"], records[1]["late"]), (False, True))

    def test_warn_canvas_score_drift_filters_and_returns(self) -> None:
        course = {
            "id": 1,
            "name": "CS 101",
            "enrollments": [
                {"type": "student", "enrollment_state": "inactive", "computed_current_score": 50.0},
                {"type": "student", "enrollment_state": "active", "computed_current_score": True},
                {"type": "student", "enrollment_state": "active", "computed_current_score": float("nan")},
                {"type": "student", "enrollment_state": "active", "computed_current_score": 90.0},
            ],
        }
        buf = io.StringIO()
        with mock.patch("sys.stderr", buf):
            score = build_grades.warn_canvas_score_drift(course, 88.0, use_custom=False)
        self.assertEqual(score, 90.0)
        self.assertIn("CS 101", buf.getvalue())
        self.assertIsNone(build_grades.warn_canvas_score_drift(course, 88.0, use_custom=True))
        self.assertIsNone(
            build_grades.warn_canvas_score_drift({**course, "hide_final_grades": True}, 88.0, use_custom=False)
        )

    def test_fetch_courses_filters_stubs_and_quotes_id(self) -> None:
        called_urls: list[str] = []

        def fake_fetch_pages(url: str, token: str) -> list[dict]:
            called_urls.append(url)
            if "/api/v1/courses?" in url:
                return [
                    {"id": None, "name": "Missing ID"},
                    {"id": 10, "access_restricted_by_date": True, "name": "Future"},
                    {"id": "42/odd", "workflow_state": "available", "name": "Active"},
                ]
            return []

        with mock.patch("build_grades.fetch_pages", side_effect=fake_fetch_pages):
            courses = build_grades.fetch_courses("https://canvas.example", "tok")
        self.assertEqual([c["id"] for c in courses], ["42/odd"])
        self.assertTrue(any("/courses/42%2Fodd/assignment_groups?" in u for u in called_urls))
        self.assertTrue(any("/courses/42%2Fodd/students/submissions?" in u for u in called_urls))

    def test_load_weights_rejects_empty_letter_inf_and_bad_group_weights(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for bad in [
                {"scale": [{"minimum": 90.0, "letter": "   ", "qpa": 4.0}], "courses": {}},
                {"scale": build_grades.DEFAULT_SCALE, "courses": {"1": {"units": float("inf")}}},
                {"scale": build_grades.DEFAULT_SCALE, "courses": {"1": {"group_weights": []}}},
                {"scale": build_grades.DEFAULT_SCALE, "courses": {"1": {"group_weights": {"g1": "high"}}}},
            ]:
                p = Path(tmp) / "bad.json"
                p.write_text(json.dumps(bad), encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    build_grades.load_weights(p)


@unittest.skipUnless(shutil.which("node"), "Node.js not available for JS engine tests")
class TestJsGradeEngine(unittest.TestCase):
    def test_python_and_js_parity_on_shared_fixture(self) -> None:
        shared_course = {
            "weighted_groups": True,
            "groups": [
                {"id": "labs", "weight": 40, "drop_lowest": 1, "drop_highest": 0, "never_drop": ["l1"]},
                {"id": "exams", "weight": 60, "drop_lowest": 0, "drop_highest": 0, "never_drop": []},
            ],
            "assignments": [
                {"id": "l1", "group_id": "labs", "points_possible": 100, "score": 60},
                {"id": "l2", "group_id": "labs", "points_possible": 100, "score": 70},
                {"id": "l3", "group_id": "labs", "points_possible": 100, "score": 90},
                {"id": "e1", "group_id": "exams", "points_possible": 100, "score": 80},
                {"id": "e2", "group_id": "exams", "points_possible": 100, "score": None},
            ],
        }
        py_pct = build_grades.compute_course_percent(
            shared_course["groups"],
            shared_course["assignments"],
            weighted_groups=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            js_file = Path(tmp) / "engine.js"
            js_file.write_text(extract_js_module(build_grades.TEMPLATE_PATH), encoding="utf-8")
            harness = f"""
const assert = require("node:assert/strict");
const {{ buildGradeEngine }} = require({json.dumps(str(js_file))});
const engine = buildGradeEngine({json.dumps(build_grades.DEFAULT_SCALE)});
const course = {json.dumps(shared_course)};

const res = engine.compute(course, a => a.score);
assert.ok(Math.abs(res.percent - {py_pct}) < 1e-9);
assert.ok(res.dropped.has("l2") && !res.dropped.has("l1"));

// ── Keep last item in group ──
const single = {{
  weighted_groups: false,
  groups: [{{ id: "g1", weight: 100, drop_lowest: 1, drop_highest: 0, never_drop: [] }}],
  assignments: [{{ id: "a1", group_id: "g1", points_possible: 100, score: 85 }}]
}};
assert.equal(engine.compute(single, a => a.score).percent, 85);

// ── Target grade solver ──
const needBMinus = engine.needed(course, 80, a => a.score);
assert.equal(needBMinus.reachable, true);
assert.ok(Math.abs(needBMinus.pct - (260 / 3)) < 0.01);

// ── Extra credit > 100% ──
const ec = {{
  weighted_groups: false,
  groups: [{{ id: "g1", weight: 0, drop_lowest: 0, drop_highest: 0, never_drop: [] }}],
  assignments: [{{ id: "a1", group_id: "g1", points_possible: 100, score: 105 }}]
}};
assert.equal(engine.compute(ec, a => a.score).percent, 105);

// ── Negative drop_lowest clamped + groupPts + tie-break parity ──
const tie = {{
  weighted_groups: false,
  groups: [{{ id: "g1", weight: 0, drop_lowest: 1, drop_highest: 0, never_drop: [] }}],
  assignments: [
    {{ id: "a1", group_id: "g1", points_possible: 10, score: 0 }},
    {{ id: "a2", group_id: "g1", points_possible: 100, score: 0 }},
    {{ id: "a3", group_id: "g1", points_possible: 100, score: 100 }}
  ]
}};
const tieRes = engine.compute(tie, a => a.score);
assert.ok(Math.abs(tieRes.percent - (10000 / 110)) < 1e-9);
assert.ok(tieRes.dropped.has("a2"));
assert.deepEqual(tieRes.groupPts.get("g1"), {{ earned: 100, possible: 110 }});

const negDrop = {{
  weighted_groups: false,
  groups: [{{ id: "g1", weight: 0, drop_lowest: -1, drop_highest: 0, never_drop: [] }}],
  assignments: [
    {{ id: "a1", group_id: "g1", points_possible: 100, score: 60 }},
    {{ id: "a2", group_id: "g1", points_possible: 100, score: 80 }}
  ]
}};
assert.equal(engine.compute(negDrop, a => a.score).dropped.size, 0);

// ── needed(): exact 0%, 0%-weight open excluded, non-monotonic drop_highest ──
const alreadySafe = {{
  weighted_groups: false,
  groups: [{{ id: "g1", weight: 0, drop_lowest: 1, drop_highest: 0, never_drop: [] }}],
  assignments: [
    {{ id: "a1", group_id: "g1", points_possible: 100, score: 88 }},
    {{ id: "a2", group_id: "g1", points_possible: 100, score: null }}
  ]
}};
assert.equal(engine.needed(alreadySafe, 87, a => a.score).pct, 0);

const zeroW = {{
  weighted_groups: true,
  groups: [
    {{ id: "g1", weight: 100, drop_lowest: 0, drop_highest: 0, never_drop: [] }},
    {{ id: "g0", weight: 0, drop_lowest: 0, drop_highest: 0, never_drop: [] }}
  ],
  assignments: [
    {{ id: "a1", group_id: "g1", points_possible: 100, score: 80 }},
    {{ id: "a2", group_id: "g0", points_possible: 100, score: null }}
  ]
}};
assert.equal(engine.needed(zeroW, 87, a => a.score), null);

const dh = {{
  weighted_groups: false,
  groups: [{{ id: "g1", weight: 0, drop_lowest: 0, drop_highest: 1, never_drop: [] }}],
  assignments: [
    {{ id: "a1", group_id: "g1", points_possible: 100, score: 80 }},
    {{ id: "a2", group_id: "g1", points_possible: 100, score: 90 }},
    {{ id: "a3", group_id: "g1", points_possible: 200, score: null }}
  ]
}};
const dhReach = engine.needed(dh, 86, a => a.score);
assert.equal(dhReach.reachable, true);
assert.ok(Math.abs(dhReach.pct - 89) < 1e-4);
const dhMiss = engine.needed(dh, 88, a => a.score);
assert.equal(dhMiss.reachable, false);
assert.ok(Math.abs(dhMiss.ceiling - (260 / 3)) < 1e-3);

// ── Natural sort sanity check for assignment ordering ──
const natItems = [
  {{ name: "FA10", id: "10" }},
  {{ name: "FA2", id: "2" }},
  {{ name: "FA1", id: "1" }}
].sort((a, b) => String(a.name ?? "").localeCompare(String(b.name ?? ""), undefined, {{ numeric: true }}) || String(a.id ?? "").localeCompare(String(b.id ?? ""), undefined, {{ numeric: true }}));
assert.deepEqual(natItems.map(x => x.name), ["FA1", "FA2", "FA10"]);
"""
            subprocess.run(["node", "-e", harness], check=True)


if __name__ == "__main__":
    unittest.main()

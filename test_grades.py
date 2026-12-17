import email.message
import io
import json
import re
import shutil
import subprocess
import tempfile
import unittest
import urllib.error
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
        with mock.patch("urllib.request.urlopen", side_effect=perm_err) as m_open, mock.patch(
            "time.sleep"
        ) as m_sleep:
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

        class _OkResp:
            headers = email.message.Message()

            def read(self) -> bytes:
                return b"[]"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with mock.patch(
            "urllib.request.urlopen", side_effect=[throttle_err, _OkResp()]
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
"""
            subprocess.run(["node", "-e", harness], check=True)


if __name__ == "__main__":
    unittest.main()

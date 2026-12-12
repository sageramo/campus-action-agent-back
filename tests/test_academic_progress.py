"""Comprehensive unit & HTTP E2E tests for Stage 2 academic progress evaluator."""
from __future__ import annotations

from contextlib import redirect_stdout
import copy
import http.client
import io
import json
from pathlib import Path
import random
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from campus_agent import __version__, storage
from campus_agent.academic_progress import (
    AcademicValidationError,
    MAX_ACADEMIC_BODY_BYTES,
    evaluate_academic_progress,
)
from campus_agent.server import CampusAgentHandler, CampusThreadingHTTPServer

SHARED_SAMPLE_PATH = Path("/Users/Amo/Documents/智能体节/outputs/第二阶段-学业规划/学业接口样例.json")
CODEX_RETEST_DIR = Path("/Users/Amo/Documents/智能体节/outputs/第二阶段-学业规划/Codex-复测样例")
CODEX_SECOND_DIR = Path("/Users/Amo/Documents/智能体节/outputs/第二阶段-学业规划/Codex-二次验收")


def _shared_fixture() -> dict:
    if SHARED_SAMPLE_PATH.exists():
        return json.loads(SHARED_SAMPLE_PATH.read_text(encoding="utf-8"))
    return {
        "request": {
            "schema_version": 1,
            "plan": {
                "id": "demo-plan",
                "version": "2026-A",
                "source": "manual",
                "groups": [
                    {"id": "core", "label": "专业必修", "kind": "all", "course_ids": ["C1", "C2"]},
                    {
                        "id": "elective",
                        "label": "实践四选一",
                        "kind": "choose",
                        "min_courses": 1,
                        "course_ids": ["P1", "P2", "P3", "P4"],
                    },
                    {
                        "id": "breadth",
                        "label": "拓展选修",
                        "kind": "credits",
                        "min_credits": "3.0",
                        "course_ids": ["B1", "B2"],
                    },
                ],
                "courses": [
                    {"id": "C1", "title": "传播学概论", "credits": "2.0"},
                    {"id": "C2", "title": "数据基础", "credits": "3.0"},
                    {"id": "P1", "title": "摄影实践", "credits": "2.0"},
                    {"id": "P2", "title": "影像创作", "credits": "2.0"},
                    {"id": "P3", "title": "录音实践", "credits": "2.0"},
                    {"id": "P4", "title": "媒体实验", "credits": "2.0"},
                    {"id": "B1", "title": "艺术导论", "credits": "1.5"},
                    {"id": "B2", "title": "视觉文化", "credits": "2.0"},
                ],
            },
            "attempts": [
                {"id": "a1", "course_id": "C1", "term": "2025-1", "status": "failed"},
                {"id": "a2", "course_id": "C1", "term": "2025-2", "status": "passed"},
                {"id": "a3", "course_id": "C2", "term": "2026-1", "status": "in_progress"},
                {"id": "a4", "course_id": "P2", "term": "2026-1", "status": "passed"},
                {"id": "a5", "course_id": "B1", "term": "2026-1", "status": "passed"},
            ],
        },
        "response": {
            "schema_version": 1,
            "plan_id": "demo-plan",
            "plan_version": "2026-A",
            "groups": [
                {
                    "id": "core",
                    "state": "in_progress",
                    "counted": ["a2"],
                    "in_progress": ["a3"],
                    "missing_courses": 1,
                    "missing_credits": None,
                },
                {
                    "id": "elective",
                    "state": "met",
                    "counted": ["a4"],
                    "in_progress": [],
                    "missing_courses": 0,
                    "missing_credits": None,
                },
                {
                    "id": "breadth",
                    "state": "gap",
                    "counted": ["a5"],
                    "in_progress": [],
                    "missing_courses": None,
                    "missing_credits": "1.5",
                },
            ],
            "pending": [],
            "suggestions": [
                {
                    "group_id": "breadth",
                    "kind": "check_offering",
                    "course_id": "B2",
                    "title": "查询《视觉文化》下学期开课安排",
                }
            ],
        },
    }


class AcademicProgressUnitTests(unittest.TestCase):
    def test_shared_sample_matches_contract_verbatim(self) -> None:
        fixture = _shared_fixture()
        result = evaluate_academic_progress(fixture["request"])
        self.assertEqual(result, fixture["response"])

    def test_empty_attempts_and_teaching_plan_never_count_as_passed(self) -> None:
        req = copy.deepcopy(_shared_fixture()["request"])
        req["attempts"] = []
        for idx, course in enumerate(req["plan"]["courses"]):
            course["recommended_term"] = f"2026-{(idx % 2) + 1}"
        req["teaching_plan"] = [
            {"course_id": "C1", "recommended_term": "2025-1", "group_id": "core", "note": "建议首年修读"},
            {"course_id": "P2", "recommended_term": "2026-1", "group_id": "elective"},
            {"course_id": "B1", "recommended_term": "2026-1", "group_id": "breadth"},
        ]
        res = evaluate_academic_progress(req)
        self.assertEqual(res["pending"], [])
        self.assertEqual(
            res["groups"],
            [
                {"id": "core", "state": "gap", "counted": [], "in_progress": [], "missing_courses": 2, "missing_credits": None},
                {"id": "elective", "state": "gap", "counted": [], "in_progress": [], "missing_courses": 1, "missing_credits": None},
                {"id": "breadth", "state": "gap", "counted": [], "in_progress": [], "missing_courses": None, "missing_credits": "3.0"},
            ],
        )

    def test_decimal_fractional_and_low_credits_accuracy(self) -> None:
        payload = {
            "schema_version": 1,
            "plan": {
                "id": "decimal-plan",
                "version": "2026-D",
                "groups": [
                    {"id": "micro", "label": "微学分专题", "kind": "credits", "min_credits": "0.3", "course_ids": ["M1", "M2", "M3"]},
                    {"id": "insufficient", "label": "低学分缺池", "kind": "credits", "min_credits": "2.0", "course_ids": ["L1"]},
                ],
                "courses": [
                    {"id": "M1", "title": "导论研讨A", "credits": "0.1"},
                    {"id": "M2", "title": "导论研讨B", "credits": "0.2"},
                    {"id": "M3", "title": "实验微课", "credits": "0.25"},
                    {"id": "L1", "title": "体育专项", "credits": "0.5"},
                ],
            },
            "attempts": [
                {"id": "x1", "course_id": "M1", "term": "2025-1", "status": "passed"},
                {"id": "x2", "course_id": "M2", "term": "2025-2", "status": "passed"},
                {"id": "x3", "course_id": "L1", "term": "2026-1", "status": "passed"},
            ],
        }
        res = evaluate_academic_progress(payload)
        self.assertEqual(
            res["groups"],
            [
                {"id": "micro", "state": "met", "counted": ["x1", "x2"], "in_progress": [], "missing_courses": None, "missing_credits": "0.0"},
                {"id": "insufficient", "state": "gap", "counted": ["x3"], "in_progress": [], "missing_courses": None, "missing_credits": "1.5"},
            ],
        )
        # Candidate pool exhausted in 'insufficient' -> falls back to verify_plan instead of fabricating courses
        self.assertEqual(
            res["suggestions"],
            [{"group_id": "insufficient", "kind": "verify_plan", "course_id": None, "title": "核对「低学分缺池」可选课程清单与学分要求"}],
        )

        # In-progress covers remaining deficit -> state=in_progress, missing_credits still excludes in_progress!
        payload2 = copy.deepcopy(payload)
        payload2["attempts"] = [
            {"id": "x1", "course_id": "M1", "term": "2025-1", "status": "passed"},
            {"id": "x2", "course_id": "M3", "term": "2026-1", "status": "in_progress"},
        ]
        res2 = evaluate_academic_progress(payload2)
        self.assertEqual(
            res2["groups"][0],
            {"id": "micro", "state": "in_progress", "counted": ["x1"], "in_progress": ["x2"], "missing_courses": None, "missing_credits": "0.2"},
        )

    def test_choose_group_four_pick_one_boundaries(self) -> None:
        base = copy.deepcopy(_shared_fixture()["request"])
        # 0 active -> gap
        base["attempts"] = [{"id": "w1", "course_id": "P1", "term": "2025-1", "status": "withdrawn"}]
        r0 = evaluate_academic_progress(base)
        self.assertEqual(r0["groups"][1], {"id": "elective", "state": "gap", "counted": [], "in_progress": [], "missing_courses": 1, "missing_credits": None})

        # 1 in_progress -> in_progress
        base["attempts"] = [{"id": "p_ip", "course_id": "P3", "term": "2026-1", "status": "in_progress"}]
        r1 = evaluate_academic_progress(base)
        self.assertEqual(r1["groups"][1], {"id": "elective", "state": "in_progress", "counted": [], "in_progress": ["p_ip"], "missing_courses": 1, "missing_credits": None})

        # 2 passed in 4-pick-1 -> met with 0 (never negative)
        base["attempts"] = [
            {"id": "p_ok1", "course_id": "P1", "term": "2025-1", "status": "passed"},
            {"id": "p_ok2", "course_id": "P4", "term": "2026-1", "status": "passed"},
        ]
        r2 = evaluate_academic_progress(base)
        self.assertEqual(r2["groups"][1], {"id": "elective", "state": "met", "counted": ["p_ok1", "p_ok2"], "in_progress": [], "missing_courses": 0, "missing_credits": None})

    def test_same_title_different_ids_and_leading_zeros(self) -> None:
        payload = {
            "schema_version": 1,
            "plan": {
                "id": "eng-plan",
                "version": "2026-E",
                "groups": [
                    {"id": "eng_a", "label": "大学英语A段", "kind": "all", "course_ids": ["001023"]},
                    {"id": "eng_b", "label": "大学英语B段", "kind": "all", "course_ids": ["001024"]},
                ],
                "courses": [
                    {"id": "001023", "title": "大学英语", "credits": "2.0"},
                    {"id": "001024", "title": "大学英语", "credits": "2.0"},
                ],
            },
            "attempts": [
                {"id": "e1", "course_id": "001023", "term": "2025-1", "status": "passed", "title": "大学英语"},
            ],
        }
        res = evaluate_academic_progress(payload)
        self.assertEqual(res["groups"][0], {"id": "eng_a", "state": "met", "counted": ["e1"], "in_progress": [], "missing_courses": 0, "missing_credits": None})
        self.assertEqual(res["groups"][1], {"id": "eng_b", "state": "gap", "counted": [], "in_progress": [], "missing_courses": 1, "missing_credits": None})

    def test_retake_duplicate_pass_failed_and_withdrawn_deduplication(self) -> None:
        req = copy.deepcopy(_shared_fixture()["request"])
        req["attempts"] = [
            {"id": "c1_fail", "course_id": "C1", "term": "2025-1", "status": "failed"},
            {"id": "c1_pass1", "course_id": "C1", "term": "2025-2", "status": "passed"},
            {"id": "c1_pass2", "course_id": "C1", "term": "2026-1", "status": "passed"},
            {"id": "c2_fail", "course_id": "C2", "term": "2025-2", "status": "failed"},
            {"id": "b1_pass", "course_id": "B1", "term": "2025-1", "status": "passed"},
            {"id": "b2_pass", "course_id": "B2", "term": "2025-2", "status": "passed"},
            {"id": "b2_wd", "course_id": "B2", "term": "2026-1", "status": "withdrawn"},
        ]
        res = evaluate_academic_progress(req)
        self.assertEqual(res["pending"], [])
        # C1 retake/duplicate pass counted ONCE (canonical earlier term/id -> c1_pass1), C2 failed only -> gap 1
        self.assertEqual(res["groups"][0], {"id": "core", "state": "gap", "counted": ["c1_pass1"], "in_progress": [], "missing_courses": 1, "missing_credits": None})
        # B2 passed once (3.5 >= 3.0 -> met, withdrawn does not conflict)
        self.assertEqual(res["groups"][2], {"id": "breadth", "state": "met", "counted": ["b1_pass", "b2_pass"], "in_progress": [], "missing_courses": None, "missing_credits": "0.0"})

    def test_cross_group_ambiguity_and_explicit_resolution(self) -> None:
        req = copy.deepcopy(_shared_fixture()["request"])
        req["plan"]["groups"][2]["course_ids"].append("P2")
        res = evaluate_academic_progress(req)
        by_id = {g["id"]: g for g in res["groups"]}
        self.assertEqual(by_id["elective"]["state"], "pending")
        self.assertEqual(by_id["elective"]["counted"], [])
        self.assertIsNone(by_id["elective"]["missing_courses"])
        self.assertEqual(by_id["breadth"]["state"], "pending")
        self.assertEqual(by_id["breadth"]["counted"], ["a5"])
        self.assertNotIn("a4", by_id["breadth"]["counted"])
        self.assertIsNone(by_id["breadth"]["missing_credits"])
        self.assertEqual(len(res["pending"]), 1)
        self.assertEqual(res["pending"][0]["code"], "cross_group_ambiguity")
        self.assertEqual(res["pending"][0]["group_ids"], ["breadth", "elective"])
        self.assertEqual(res["pending"][0]["attempt_ids"], ["a4"])

        # Explicit user assignment resolves ambiguity cleanly without guessing
        for attempt in req["attempts"]:
            if attempt["id"] == "a4":
                attempt["group_id"] = "elective"
        resolved = evaluate_academic_progress(req)
        self.assertEqual(resolved["pending"], [])
        self.assertEqual(resolved["groups"][1]["state"], "met")
        self.assertEqual(resolved["groups"][1]["counted"], ["a4"])
        self.assertEqual(resolved["groups"][2]["state"], "gap")
        self.assertEqual(resolved["groups"][2]["missing_credits"], "1.5")

    def test_missing_course_id_never_auto_matches_by_title(self) -> None:
        req = copy.deepcopy(_shared_fixture()["request"])
        req["attempts"] = [
            {"id": "m_null", "course_id": None, "term": "2026-1", "status": "passed", "title": "数据基础"},
            {"id": "m_empty", "course_id": "", "term": "2026-1", "status": "in_progress", "title": "视觉文化"},
        ]
        res = evaluate_academic_progress(req)
        self.assertEqual([g["state"] for g in res["groups"]], ["pending", "gap", "pending"])
        self.assertEqual(res["groups"][0]["counted"], [])
        self.assertEqual(res["groups"][2]["in_progress"], [])
        self.assertEqual([p["code"] for p in res["pending"]], ["missing_course_id", "missing_course_id"])
        self.assertEqual(res["pending"][0]["group_ids"], ["breadth"])
        self.assertEqual(res["pending"][0]["attempt_ids"], ["m_empty"])
        self.assertEqual(res["pending"][1]["group_ids"], ["core"])
        self.assertEqual(res["pending"][1]["attempt_ids"], ["m_null"])

    def test_substitutions_exclusive_branches_manual_rules_conflicts_and_credit_mismatch(self) -> None:
        # 1) Unverified substitution & disputed substitution
        req_sub = copy.deepcopy(_shared_fixture()["request"])
        req_sub["attempts"].append({"id": "sub_a", "course_id": "X_ALT", "term": "2026-1", "status": "passed", "substitute_for": "C2"})
        res_sub = evaluate_academic_progress(req_sub)
        self.assertEqual(res_sub["groups"][0]["state"], "pending")
        self.assertTrue(any(p["code"] == "unverified_substitution" and p["attempt_ids"] == ["sub_a"] for p in res_sub["pending"]))

        req_sub2 = copy.deepcopy(_shared_fixture()["request"])
        req_sub2["substitutions"] = [
            {"id": "s1", "from_course_id": "X_OLD", "to_course_id": "B2", "status": "disputed", "group_id": "breadth"}
        ]
        req_sub2["attempts"].append({"id": "x_old_pass", "course_id": "X_OLD", "term": "2026-1", "status": "passed"})
        res_sub2 = evaluate_academic_progress(req_sub2)
        self.assertEqual(res_sub2["groups"][2]["state"], "pending")
        self.assertEqual(res_sub2["pending"][0]["code"], "unverified_substitution")
        self.assertEqual(res_sub2["pending"][0]["attempt_ids"], ["x_old_pass"])

        # 2) Exclusive branch & manual rule
        req_rules = copy.deepcopy(_shared_fixture()["request"])
        req_rules["plan"]["courses"].append({"id": "EX1", "title": "方向选修一", "credits": "2.0"})
        req_rules["plan"]["groups"].append(
            {"id": "track_a", "label": "方向A", "kind": "exclusive_branch", "course_ids": ["EX1"], "exclusive_group_ids": ["elective"]}
        )
        req_rules["plan"]["unrecognized_rules"] = [{"id": "r1", "group_ids": ["breadth"], "description": "需院系学术委员会认定"}]
        res_rules = evaluate_academic_progress(req_rules)
        codes = {p["code"] for p in res_rules["pending"]}
        self.assertEqual(codes, {"exclusive_branch", "unsupported_rule"})
        by_id = {g["id"]: g for g in res_rules["groups"]}
        self.assertEqual(by_id["track_a"]["state"], "pending")
        self.assertEqual(by_id["elective"]["state"], "pending")
        self.assertEqual(by_id["breadth"]["state"], "pending")

        # 3) Same-term conflict & passed+in_progress conflict
        req_conf = copy.deepcopy(_shared_fixture()["request"])
        req_conf["attempts"].append({"id": "a_conf", "course_id": "B1", "term": "2026-1", "status": "failed"})
        res_conf = evaluate_academic_progress(req_conf)
        self.assertEqual(res_conf["groups"][2]["state"], "pending")
        self.assertEqual(res_conf["pending"][0]["code"], "evidence_conflict")
        self.assertEqual(res_conf["pending"][0]["attempt_ids"], ["a5", "a_conf"])

        # 4) Credit mismatch
        req_cm = copy.deepcopy(_shared_fixture()["request"])
        req_cm["attempts"][-1]["credits"] = "2.0"  # plan B1 is 1.5
        res_cm = evaluate_academic_progress(req_cm)
        self.assertEqual(res_cm["groups"][2]["state"], "pending")
        self.assertEqual(res_cm["pending"][0]["code"], "credit_mismatch")

    def test_different_plan_versions_with_same_attempts(self) -> None:
        fixture = _shared_fixture()["request"]
        res_a = evaluate_academic_progress(fixture)
        plan_b = copy.deepcopy(fixture)
        plan_b["plan"]["version"] = "2026-B"
        plan_b["plan"]["courses"] = [c for c in plan_b["plan"]["courses"] if c["id"] != "B1"] + [
            {"id": "B3", "title": "新媒体美学", "credits": "3.0"}
        ]
        plan_b["plan"]["groups"][2]["course_ids"] = ["B2", "B3"]
        res_b = evaluate_academic_progress(plan_b)
        self.assertEqual((res_a["plan_version"], res_b["plan_version"]), ("2026-A", "2026-B"))
        self.assertEqual((res_a["groups"][2]["missing_credits"], res_b["groups"][2]["missing_credits"]), ("1.5", "3.0"))
        self.assertEqual(res_b["pending"][0]["code"], "unmapped_course")
        self.assertEqual(res_b["pending"][0]["attempt_ids"], ["a5"])

    def test_malformed_inputs_and_forbidden_sensitive_fields_sanitized(self) -> None:
        base = _shared_fixture()["request"]
        bad_cases: list[tuple[object, str]] = [
            (["not-an-object"], "academic_invalid_type"),
            ({**base, "schema_version": 2}, "academic_unsupported_schema"),
            ({**base, "schema_version": True}, "academic_unsupported_schema"),
            ({**base, "extra_field": 1}, "academic_unknown_field"),
            ({**base, "student_id": "20260001"}, "academic_forbidden_field"),
            ({**base, "attempts": [{**base["attempts"][0], "gpa": "3.99"}]}, "academic_forbidden_field"),
        ]
        for bad, expected_code in bad_cases:
            with self.assertRaises(AcademicValidationError) as ctx:
                evaluate_academic_progress(bad)
            self.assertEqual(ctx.exception.code, expected_code)
            self.assertNotIn("20260001", str(ctx.exception))
            self.assertNotIn("3.99", str(ctx.exception))

        # Duplicate IDs, unknown course refs, bad credits, bad rules, bad status
        dup_course = copy.deepcopy(base)
        dup_course["plan"]["courses"].append({"id": "C1", "title": "重复", "credits": "2.0"})
        with self.assertRaises(AcademicValidationError) as c1:
            evaluate_academic_progress(dup_course)
        self.assertEqual(c1.exception.code, "academic_duplicate_id")

        bad_ref = copy.deepcopy(base)
        bad_ref["plan"]["groups"][0]["course_ids"].append("NO_SUCH_COURSE")
        with self.assertRaises(AcademicValidationError) as c2:
            evaluate_academic_progress(bad_ref)
        self.assertEqual(c2.exception.code, "academic_invalid_reference")

        bad_credit_float = copy.deepcopy(base)
        bad_credit_float["plan"]["courses"][0]["credits"] = 2.0
        with self.assertRaises(AcademicValidationError) as c3:
            evaluate_academic_progress(bad_credit_float)
        self.assertEqual(c3.exception.code, "academic_invalid_credit")

        bad_credit_neg = copy.deepcopy(base)
        bad_credit_neg["plan"]["courses"][0]["credits"] = "-1.0"
        with self.assertRaises(AcademicValidationError) as c4:
            evaluate_academic_progress(bad_credit_neg)
        self.assertEqual(c4.exception.code, "academic_invalid_credit")

        bad_status = copy.deepcopy(base)
        bad_status["attempts"][0]["status"] = "completed"
        with self.assertRaises(AcademicValidationError) as c5:
            evaluate_academic_progress(bad_status)
        self.assertEqual(c5.exception.code, "academic_invalid_status")

        bad_choose = copy.deepcopy(base)
        bad_choose["plan"]["groups"][1]["min_courses"] = True
        with self.assertRaises(AcademicValidationError) as c6:
            evaluate_academic_progress(bad_choose)
        self.assertEqual(c6.exception.code, "academic_invalid_type")

    def test_repeatability_and_order_permutation_invariance(self) -> None:
        base = _shared_fixture()["request"]
        expected = evaluate_academic_progress(base)
        # Repeat evaluation produces identical output
        for _ in range(5):
            self.assertEqual(evaluate_academic_progress(copy.deepcopy(base)), expected)

        # Permuting attempts, courses, and group course_ids leaves group summaries, pending, and suggestions invariant
        rng = random.Random(20261212)
        for _ in range(8):
            shuffled = copy.deepcopy(base)
            rng.shuffle(shuffled["attempts"])
            rng.shuffle(shuffled["plan"]["courses"])
            for g in shuffled["plan"]["groups"]:
                rng.shuffle(g["course_ids"])
            actual = evaluate_academic_progress(shuffled)
            self.assertEqual(actual, expected)

        # Permuting plan.groups order keeps each group's evaluated dictionary & pending identical
        perm_groups = copy.deepcopy(base)
        perm_groups["plan"]["groups"] = list(reversed(perm_groups["plan"]["groups"]))
        res_perm = evaluate_academic_progress(perm_groups)
        self.assertEqual({g["id"]: g for g in res_perm["groups"]}, {g["id"]: g for g in expected["groups"]})
        self.assertEqual(res_perm["pending"], expected["pending"])

    def _build_codex_fixture(self, name: str) -> dict:
        if (CODEX_RETEST_DIR / name).exists():
            return json.loads((CODEX_RETEST_DIR / name).read_text(encoding="utf-8"))
        req = copy.deepcopy(_shared_fixture()["request"])
        if name == "01.json":
            req["attempts"][3]["substitute_for"] = "B2"
        elif name == "02.json":
            req["substitutions"] = [{"id": "s", "from_course_id": "P2", "to_course_id": "B2", "status": "pending"}]
        elif name == "03.json":
            req["attempts"].append({"id": "a6", "course_id": "P2", "term": "2026-1", "status": "passed", "credits": "3.0"})
        elif name == "04.json":
            req["plan"]["groups"][2]["course_ids"].append("P2")
            req["attempts"][3]["group_id"] = "elective"
        elif name == "05.json":
            req["attempts"][0]["term"] = "9"
            req["attempts"][1]["term"] = "10"
        elif name == "06.json":
            req["attempts"][0]["term"] = "10"
            req["attempts"][1]["term"] = "9"
        return req

    def _build_second_fixture(self, name: str) -> dict:
        if (CODEX_SECOND_DIR / name).exists():
            return json.loads((CODEX_SECOND_DIR / name).read_text(encoding="utf-8"))
        req = copy.deepcopy(_shared_fixture()["request"])
        if name == "07.json":
            req["attempts"][3]["substitute_for"] = "B2"
            req["attempts"][3]["group_id"] = "elective"
        elif name == "08.json":
            req["substitutions"] = [{"id": "s", "from_course_id": "P2", "to_course_id": "B2", "status": "pending", "group_id": "elective"}]
        elif name == "09.json":
            req["attempts"][3]["substitute_for"] = "B2"
            req["attempts"][3]["group_id"] = "breadth"
        elif name == "10.json":
            req["attempts"][0]["term"] = "第九学期"
            req["attempts"][1]["term"] = "第十学期"
        elif name == "11.json":
            req["attempts"][0]["term"] = "未知学期"
            req["attempts"][1]["term"] = "第十学期"
        elif name == "12.json":
            req["attempts"][3]["group_id"] = "core"
        return req

    def test_codex_retest_01_to_06_fixtures(self) -> None:
        r1 = evaluate_academic_progress(self._build_codex_fixture("01.json"))
        self.assertEqual([g["state"] for g in r1["groups"]], ["in_progress", "gap", "pending"])
        self.assertEqual(r1["pending"][0]["code"], "unverified_substitution")
        self.assertEqual([s["course_id"] for s in r1["suggestions"]], ["P1", "P3", "P4"])

        r2 = evaluate_academic_progress(self._build_codex_fixture("02.json"))
        self.assertEqual([g["state"] for g in r2["groups"]], ["in_progress", "gap", "pending"])
        self.assertEqual(r2["pending"][0]["code"], "unverified_substitution")
        self.assertEqual([s["course_id"] for s in r2["suggestions"]], ["P1", "P3", "P4"])

        r3 = evaluate_academic_progress(self._build_codex_fixture("03.json"))
        self.assertEqual([g["state"] for g in r3["groups"]], ["in_progress", "pending", "gap"])
        self.assertEqual(r3["pending"][0]["code"], "credit_mismatch")
        self.assertEqual([s["course_id"] for s in r3["suggestions"]], ["B2"])

        r4 = evaluate_academic_progress(self._build_codex_fixture("04.json"))
        self.assertEqual([g["state"] for g in r4["groups"]], ["in_progress", "met", "gap"])
        self.assertEqual(r4["groups"][2]["missing_credits"], "1.5")
        self.assertEqual(r4["pending"], [])
        self.assertEqual([(s["group_id"], s["kind"], s["course_id"]) for s in r4["suggestions"]], [("breadth", "check_offering", "B2")])

        r5 = evaluate_academic_progress(self._build_codex_fixture("05.json"))
        self.assertEqual([g["state"] for g in r5["groups"]], ["in_progress", "met", "gap"])
        self.assertEqual(r5["groups"][0]["counted"], ["a2"])
        self.assertEqual(r5["pending"], [])

        r6 = evaluate_academic_progress(self._build_codex_fixture("06.json"))
        self.assertEqual([g["state"] for g in r6["groups"]], ["pending", "met", "gap"])
        self.assertEqual(r6["pending"][0]["code"], "evidence_conflict")
        self.assertEqual(r6["pending"][0]["attempt_ids"], ["a1", "a2"])

    def test_term_ordering_matrix_mixed_formats_and_shuffle(self) -> None:
        def eval_terms(failed_term: str, passed_term: str, *, swapped: bool = False) -> dict:
            req = copy.deepcopy(_shared_fixture()["request"])
            a1 = {"id": "a1", "course_id": "C1", "term": failed_term, "status": "failed"}
            a2 = {"id": "a2", "course_id": "C1", "term": passed_term, "status": "passed"}
            req["attempts"] = ([a2, a1] if swapped else [a1, a2]) + req["attempts"][2:]
            return evaluate_academic_progress(req)

        # Chronological valid retakes (failed earlier -> passed later) across all supported schemes
        for earlier, later in [
            ("9", "10"),
            ("09", "10"),
            ("第9学期", "第10学期"),
            ("第九学期", "第十学期"),
            ("2025-1", "2025-2"),
            ("2025-2026-1", "2025-2026-2"),
            ("2025-2026学年第一学期", "2025-2026学年第二学期"),
            ("2025-2026学年秋", "2025-2026学年春"),
            ("2025秋", "2026春"),
            ("大一上", "大一下"),
            ("大一下", "大二上"),
        ]:
            for swapped in (False, True):
                res = eval_terms(earlier, later, swapped=swapped)
                self.assertEqual(res["groups"][0]["state"], "in_progress", f"failed on {earlier}->{later} swapped={swapped}")
                self.assertEqual(res["groups"][0]["counted"], ["a2"])
                self.assertEqual(res["pending"], [])

        # Reversed retakes (passed earlier -> failed later) MUST trigger evidence_conflict regardless of order
        for failed_later, passed_earlier in [
            ("10", "9"),
            ("第10学期", "第9学期"),
            ("第十学期", "第九学期"),
            ("2026春", "2025秋"),
            ("2025-2026学年春", "2025-2026学年秋"),
            ("大二上", "大一下"),
            ("09", "9"),  # normalized equal term
        ]:
            for swapped in (False, True):
                res = eval_terms(failed_later, passed_earlier, swapped=swapped)
                self.assertEqual(res["groups"][0]["state"], "pending", f"expected conflict for failed={failed_later} passed={passed_earlier}")
                self.assertEqual(res["pending"][0]["code"], "evidence_conflict")

        # Mixed / uncomparable term schemes MUST NOT guess order -> evidence_conflict pending
        for t_a, t_b in [
            ("9", "2026-1"),
            ("2025-1", "2025秋"),
            ("大一上", "2026-1"),
            ("未知批次A", "未知批次B"),
        ]:
            res_fwd = eval_terms(t_a, t_b, swapped=False)
            res_rev = eval_terms(t_a, t_b, swapped=True)
            self.assertEqual(res_fwd["groups"][0]["state"], "pending")
            self.assertEqual(res_fwd["pending"][0]["code"], "evidence_conflict")
            self.assertEqual(res_fwd, res_rev)

        # Duplicate pass canonical choice picks earlier numeric term ("9" < "10"), order-invariant
        dup_req = copy.deepcopy(_shared_fixture()["request"])
        dup_req["attempts"] = [
            {"id": "p_late", "course_id": "C1", "term": "10", "status": "passed"},
            {"id": "p_early", "course_id": "C1", "term": "9", "status": "passed"},
        ] + dup_req["attempts"][2:]
        r_dup1 = evaluate_academic_progress(dup_req)
        dup_req["attempts"][0], dup_req["attempts"][1] = dup_req["attempts"][1], dup_req["attempts"][0]
        r_dup2 = evaluate_academic_progress(dup_req)
        self.assertEqual(r_dup1["groups"][0]["counted"], ["p_early"])
        self.assertEqual(r_dup1, r_dup2)

    def test_global_suggestion_exclusion_in_progress_and_verify_plan_fallback(self) -> None:
        # Both passed & in_progress courses assigned to elective MUST NOT be suggested for breadth
        req = copy.deepcopy(_shared_fixture()["request"])
        req["plan"]["groups"][1]["course_ids"] = ["P1", "P2"]
        req["plan"]["groups"][2]["course_ids"] = ["B1", "P2", "P1"]
        req["attempts"] = [
            {"id": "a_p2_pass", "course_id": "P2", "term": "2026-1", "status": "passed", "group_id": "elective"},
            {"id": "a_p1_ip", "course_id": "P1", "term": "2026-1", "status": "in_progress", "group_id": "elective"},
            {"id": "a_b1_pass", "course_id": "B1", "term": "2026-1", "status": "passed"},
        ]
        res = evaluate_academic_progress(req)
        self.assertEqual([g["state"] for g in res["groups"]], ["gap", "met", "gap"])
        breadth_sugs = [s for s in res["suggestions"] if s["group_id"] == "breadth"]
        # P1 is globally in_progress, P2 is globally passed, B1 is passed -> no check_offering left -> verify_plan!
        self.assertEqual(
            breadth_sugs,
            [{"group_id": "breadth", "kind": "verify_plan", "course_id": None, "title": "核对「拓展选修」可选课程清单与学分要求"}],
        )
        # Meanwhile failed-only C1 in core STILL receives a check_offering suggestion for retaking
        req["attempts"].append({"id": "c1_fail", "course_id": "C1", "term": "2025-1", "status": "failed"})
        res_with_fail = evaluate_academic_progress(req)
        core_cids = [s["course_id"] for s in res_with_fail["suggestions"] if s["group_id"] == "core"]
        self.assertEqual(core_cids, ["C1", "C2"])

    def test_codex_second_acceptance_07_to_12_fixtures(self) -> None:
        # 07: attempt has group_id=elective (valid for P2) and substitute_for=B2 -> breadth pending, elective gap, no B2/P2 suggestion
        r7 = evaluate_academic_progress(self._build_second_fixture("07.json"))
        self.assertEqual([g["state"] for g in r7["groups"]], ["in_progress", "gap", "pending"])
        self.assertEqual(r7["groups"][2]["counted"], ["a5"])
        self.assertEqual(len(r7["pending"]), 1)
        self.assertEqual(r7["pending"][0]["code"], "unverified_substitution")
        self.assertEqual(r7["pending"][0]["group_ids"], ["breadth"])
        self.assertEqual(r7["pending"][0]["attempt_ids"], ["a4"])
        self.assertEqual([s["course_id"] for s in r7["suggestions"]], ["P1", "P3", "P4"])

        # 08: top-level substitution.group_id=elective does NOT contain to_course_id=B2 -> 400
        with self.assertRaises(AcademicValidationError) as c8:
            evaluate_academic_progress(self._build_second_fixture("08.json"))
        self.assertEqual((c8.exception.status, c8.exception.code), (400, "academic_invalid_reference"))

        # 09: attempt.group_id=breadth does NOT contain course_id=P2 -> 400
        with self.assertRaises(AcademicValidationError) as c9:
            evaluate_academic_progress(self._build_second_fixture("09.json"))
        self.assertEqual((c9.exception.status, c9.exception.code), (400, "academic_invalid_reference"))

        # 10: Chinese 第九学期 failed -> 第十学期 passed -> valid retake
        r10 = evaluate_academic_progress(self._build_second_fixture("10.json"))
        self.assertEqual([g["state"] for g in r10["groups"]], ["in_progress", "met", "gap"])
        self.assertEqual(r10["groups"][0]["counted"], ["a2"])
        self.assertEqual(r10["pending"], [])
        self.assertEqual([s["course_id"] for s in r10["suggestions"]], ["B2"])

        # 11: Unknown vs Chinese term -> evidence_conflict
        r11 = evaluate_academic_progress(self._build_second_fixture("11.json"))
        self.assertEqual([g["state"] for g in r11["groups"]], ["pending", "met", "gap"])
        self.assertEqual(r11["pending"][0]["code"], "evidence_conflict")

        # 12: attempt.group_id=core does NOT contain course_id=P2 -> 400
        with self.assertRaises(AcademicValidationError) as c12:
            evaluate_academic_progress(self._build_second_fixture("12.json"))
        self.assertEqual((c12.exception.status, c12.exception.code), (400, "academic_invalid_reference"))

    def test_substitution_group_isolation_multi_target_rejected_and_reversed(self) -> None:
        base = _shared_fixture()["request"]

        # 1) Same-group substitution via attempt.substitute_for and via top-level substitutions
        same_att = copy.deepcopy(base)
        same_att["attempts"][3]["group_id"] = "elective"
        same_att["attempts"][3]["substitute_for"] = "P1"
        r_same1 = evaluate_academic_progress(same_att)
        self.assertEqual([g["state"] for g in r_same1["groups"]], ["in_progress", "pending", "gap"])
        self.assertEqual(r_same1["pending"][0]["group_ids"], ["elective"])
        self.assertEqual(r_same1["pending"][0]["attempt_ids"], ["a4"])

        same_top = copy.deepcopy(base)
        same_top["substitutions"] = [{"id": "s_same", "from_course_id": "P2", "to_course_id": "P1", "status": "pending", "group_id": "elective"}]
        r_same2 = evaluate_academic_progress(same_top)
        self.assertEqual([g["state"] for g in r_same2["groups"]], ["in_progress", "pending", "gap"])
        self.assertEqual(r_same2["pending"][0]["group_ids"], ["elective"])

        # 2) Multiple target groups: B2 appears in both breadth and minor
        def make_multi() -> dict:
            m = copy.deepcopy(base)
            m["plan"]["courses"].append({"id": "M_EXTRA", "title": "辅修必选", "credits": "2.0"})
            m["plan"]["groups"].append({"id": "minor", "label": "辅修模块", "kind": "credits", "min_credits": "4.0", "course_ids": ["B2", "M_EXTRA"]})
            return m

        multi_att = make_multi()
        multi_att["attempts"][3]["group_id"] = "elective"
        multi_att["attempts"][3]["substitute_for"] = "B2"
        r_ma = evaluate_academic_progress(multi_att)
        self.assertEqual([g["state"] for g in r_ma["groups"]], ["in_progress", "gap", "pending", "pending"])
        self.assertEqual(r_ma["pending"][0]["group_ids"], ["breadth", "minor"])

        multi_top_all = make_multi()
        multi_top_all["substitutions"] = [{"id": "s_all", "from_course_id": "P2", "to_course_id": "B2", "status": "unverified", "group_id": None}]
        r_mta = evaluate_academic_progress(multi_top_all)
        self.assertEqual([g["state"] for g in r_mta["groups"]], ["in_progress", "gap", "pending", "pending"])
        self.assertEqual(r_mta["pending"][0]["group_ids"], ["breadth", "minor"])

        multi_top_one = make_multi()
        multi_top_one["substitutions"] = [{"id": "s_one", "from_course_id": "P2", "to_course_id": "B2", "status": "unverified", "group_id": "breadth"}]
        r_mto = evaluate_academic_progress(multi_top_one)
        self.assertEqual([g["state"] for g in r_mto["groups"]], ["in_progress", "gap", "pending", "gap"])
        self.assertEqual(r_mto["pending"][0]["group_ids"], ["breadth"])
        self.assertEqual([s["course_id"] for s in r_mto["suggestions"]], ["P1", "P3", "P4", "B2", "M_EXTRA"])

        # 3) Unrelated group rejections (out-of-plan attempt group_id & unrelated sub group_id)
        ext_bad = copy.deepcopy(base)
        ext_bad["attempts"].append({"id": "a_ext", "course_id": "OUT_999", "term": "2026-1", "status": "passed", "group_id": "core"})
        with self.assertRaises(AcademicValidationError) as c_ext:
            evaluate_academic_progress(ext_bad)
        self.assertEqual(c_ext.exception.code, "academic_invalid_reference")

        sub_unrel = copy.deepcopy(base)
        sub_unrel["substitutions"] = [{"id": "s_bad", "from_course_id": "P2", "to_course_id": "B2", "status": "pending", "group_id": "core"}]
        with self.assertRaises(AcademicValidationError) as c_unrel:
            evaluate_academic_progress(sub_unrel)
        self.assertEqual(c_unrel.exception.code, "academic_invalid_reference")

        # 4) Rejected substitution ignores claim and counts original course cleanly (still validates group_id)
        sub_rej = copy.deepcopy(base)
        sub_rej["substitutions"] = [{"id": "s_rej", "from_course_id": "P2", "to_course_id": "B2", "status": "rejected", "group_id": "breadth"}]
        r_rej = evaluate_academic_progress(sub_rej)
        self.assertEqual([g["state"] for g in r_rej["groups"]], ["in_progress", "met", "gap"])
        self.assertEqual(r_rej["pending"], [])
        self.assertEqual([s["course_id"] for s in r_rej["suggestions"]], ["B2"])

        sub_rej_bad = copy.deepcopy(base)
        sub_rej_bad["substitutions"] = [{"id": "s_rej_bad", "from_course_id": "P2", "to_course_id": "B2", "status": "rejected", "group_id": "elective"}]
        with self.assertRaises(AcademicValidationError) as c_rb:
            evaluate_academic_progress(sub_rej_bad)
        self.assertEqual(c_rb.exception.code, "academic_invalid_reference")

        # 5) Reversed order invariance across 07, same-group, multi-target, and rejected-substitution cases
        f7 = self._build_second_fixture("07.json")
        r7_expected = evaluate_academic_progress(f7)
        for sample, exp in [(f7, r7_expected), (same_att, r_same1), (multi_att, r_ma), (sub_rej, r_rej)]:
            rev = copy.deepcopy(sample)
            rev["attempts"].reverse()
            rev["plan"]["courses"].reverse()
            if "substitutions" in rev:
                rev["substitutions"].reverse()
            rev["plan"]["groups"].reverse()
            res_rev = evaluate_academic_progress(rev)
            self.assertEqual({g["id"]: g for g in res_rev["groups"]}, {g["id"]: g for g in exp["groups"]})
            self.assertEqual(res_rev["pending"], exp["pending"])
            self.assertEqual(sorted((s["group_id"], s["kind"], s["course_id"]) for s in res_rev["suggestions"]), sorted((s["group_id"], s["kind"], s["course_id"]) for s in exp["suggestions"]))


class AcademicProgressHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "academic_test.db"
        storage.reset_db_for_tests(self.db_path)
        self.server = CampusThreadingHTTPServer(("127.0.0.1", 0), CampusAgentHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        storage.reset_db_for_tests(None)
        self.tmp.cleanup()

    def _req(self, method: str, path: str, body: object | None = None, token: str | None = None, raw_bytes: bytes | None = None) -> tuple[int, dict, dict[str, str]]:
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        payload = raw_bytes if raw_bytes is not None else (json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None)
        try:
            conn.request(method, path, payload, headers)
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, data, hdrs
        finally:
            conn.close()

    def test_auth_health_http_roundtrip_zero_side_effects_and_zero_pii_logging(self) -> None:
        # 1. Health check capability & version
        st_h, health, hdr_h = self._req("GET", "/api/health")
        self.assertEqual(st_h, 200)
        self.assertEqual(health["version"], __version__)
        self.assertIn("academic_progress_v1", health["capabilities"])
        self.assertTrue(hdr_h.get("x-request-id", "").startswith("req-"))

        fixture = _shared_fixture()
        # 2. Unauthenticated rejected 401
        st_unauth, unauth_body, _ = self._req("POST", "/api/v3/academic/progress", fixture["request"])
        self.assertEqual(st_unauth, 401)
        self.assertEqual(unauth_body["code"], "auth_required")

        # 3. Register and snapshot DB counts/workspace revision before academic call
        st_reg, reg, _ = self._req("POST", "/api/v3/auth/register", {"email": "acad@example.edu.cn", "password": "SafePassword123"})
        self.assertEqual(st_reg, 200)
        token = reg["token"]
        st_ws1, ws1, _ = self._req("GET", "/api/v3/workspace", token=token)
        self.assertEqual(st_ws1, 200)

        with sqlite3.connect(self.db_path) as db_conn:
            all_tables = [r[0] for r in db_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            counts_before = {
                tbl: db_conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]
                for tbl in all_tables
            }

        # 4. Call /api/v3/academic/progress with stdout capture & external model blockers
        buf = io.StringIO()
        req = copy.deepcopy(fixture["request"])
        with redirect_stdout(buf), \
             patch("campus_agent.server.extract_notice", side_effect=AssertionError("academic must not call LLM")), \
             patch("campus_agent.server.agenda_chat", side_effect=AssertionError("academic must not call LLM")):
            st_ok, ok_body, ok_hdrs = self._req("POST", "/api/v3/academic/progress", req, token=token)
            # Repeat call
            st_ok2, ok_body2, _ = self._req("POST", "/api/v3/academic/progress", req, token=token)
            # Forbidden sensitive field
            bad_req = copy.deepcopy(req)
            bad_req["student_name"] = "绝密测试姓名张三"
            bad_req["gpa"] = "3.85"
            st_bad, bad_body, _ = self._req("POST", "/api/v3/academic/progress", bad_req, token=token)

        self.assertEqual(st_ok, 200)
        self.assertEqual(ok_body, fixture["response"])
        self.assertEqual((st_ok2, ok_body2), (200, fixture["response"]))
        self.assertEqual(ok_hdrs.get("x-server-version"), __version__)
        self.assertIn("total;dur=", ok_hdrs.get("server-timing", ""))

        self.assertEqual(st_bad, 400)
        self.assertEqual(bad_body["code"], "academic_forbidden_field")
        self.assertNotIn("绝密测试姓名张三", bad_body["error"])
        self.assertNotIn("3.85", bad_body["error"])

        # 5. Oversized > 256 KiB payload -> 413 (send oversized Content-Length header cleanly to avoid client sendall RST race)
        conn_big = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            conn_big.putrequest("POST", "/api/v3/academic/progress")
            conn_big.putheader("Content-Type", "application/json")
            conn_big.putheader("Authorization", f"Bearer {token}")
            conn_big.putheader("Content-Length", str(MAX_ACADEMIC_BODY_BYTES + 128))
            conn_big.endheaders()
            resp_big = conn_big.getresponse()
            st_big = resp_big.status
            big_body = json.loads(resp_big.read().decode("utf-8"))
        finally:
            conn_big.close()
        self.assertEqual(st_big, 413)
        self.assertEqual(big_body["code"], "payload_too_large")

        # 6. Zero DB side effects & zero PII in [timing] logs
        st_ws2, ws2, _ = self._req("GET", "/api/v3/workspace", token=token)
        self.assertEqual((st_ws2, ws2["revision"], ws2["snapshot"]), (200, ws1["revision"], ws1["snapshot"]))
        with sqlite3.connect(self.db_path) as db_conn:
            all_tables_after = [r[0] for r in db_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            counts_after = {
                tbl: db_conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]
                for tbl in all_tables_after
            }
        self.assertEqual(counts_before, counts_after)

        logs = buf.getvalue()
        for forbidden_token in ("传播学概论", "视觉文化", "demo-plan", "绝密测试姓名张三", "3.85", "SafePassword123"):
            self.assertNotIn(forbidden_token, logs)

    def test_codex_retest_01_to_06_http_roundtrip_zero_side_effects(self) -> None:
        st_reg, reg, _ = self._req("POST", "/api/v3/auth/register", {"email": "retest@example.edu.cn", "password": "SafePassword123"})
        self.assertEqual(st_reg, 200)
        token = reg["token"]
        st_ws1, ws1, _ = self._req("GET", "/api/v3/workspace", token=token)
        self.assertEqual(st_ws1, 200)

        for fname in ("01.json", "02.json", "03.json", "04.json", "05.json", "06.json"):
            payload = AcademicProgressUnitTests()._build_codex_fixture(fname)
            st, body, _ = self._req("POST", "/api/v3/academic/progress", payload, token=token)
            self.assertEqual(st, 200, f"HTTP failed on {fname}")
            if fname in {"01.json", "02.json"}:
                self.assertEqual(body["pending"][0]["code"], "unverified_substitution")
                self.assertNotIn("P2", [s["course_id"] for s in body["suggestions"]])
            elif fname == "03.json":
                self.assertEqual(body["pending"][0]["code"], "credit_mismatch")
            elif fname == "04.json":
                self.assertEqual([g["state"] for g in body["groups"]], ["in_progress", "met", "gap"])
                self.assertEqual([s["course_id"] for s in body["suggestions"]], ["B2"])
            elif fname == "05.json":
                self.assertEqual([g["state"] for g in body["groups"]], ["in_progress", "met", "gap"])
                self.assertEqual(body["pending"], [])
            elif fname == "06.json":
                self.assertEqual(body["groups"][0]["state"], "pending")
                self.assertEqual(body["pending"][0]["code"], "evidence_conflict")

        st_ws2, ws2, _ = self._req("GET", "/api/v3/workspace", token=token)
        self.assertEqual((st_ws2, ws2["revision"], ws2["snapshot"]), (200, ws1["revision"], ws1["snapshot"]))

    def test_codex_second_acceptance_07_to_12_http_roundtrip_zero_side_effects(self) -> None:
        st_reg, reg, _ = self._req("POST", "/api/v3/auth/register", {"email": "second@example.edu.cn", "password": "SafePassword123"})
        self.assertEqual(st_reg, 200)
        token = reg["token"]
        st_ws1, ws1, _ = self._req("GET", "/api/v3/workspace", token=token)
        self.assertEqual(st_ws1, 200)

        for fname in ("07.json", "08.json", "09.json", "10.json", "11.json", "12.json"):
            payload = AcademicProgressUnitTests()._build_second_fixture(fname)
            st, body, _ = self._req("POST", "/api/v3/academic/progress", payload, token=token)
            if fname in {"08.json", "09.json", "12.json"}:
                self.assertEqual((st, body.get("code")), (400, "academic_invalid_reference"), f"expected 400 on {fname}")
            elif fname == "07.json":
                self.assertEqual(st, 200)
                self.assertEqual([g["state"] for g in body["groups"]], ["in_progress", "gap", "pending"])
                self.assertEqual(body["pending"][0]["group_ids"], ["breadth"])
                self.assertEqual([s["course_id"] for s in body["suggestions"]], ["P1", "P3", "P4"])
            elif fname == "10.json":
                self.assertEqual(st, 200)
                self.assertEqual([g["state"] for g in body["groups"]], ["in_progress", "met", "gap"])
                self.assertEqual(body["pending"], [])
            elif fname == "11.json":
                self.assertEqual(st, 200)
                self.assertEqual(body["groups"][0]["state"], "pending")
                self.assertEqual(body["pending"][0]["code"], "evidence_conflict")

        st_ws2, ws2, _ = self._req("GET", "/api/v3/workspace", token=token)
        self.assertEqual((st_ws2, ws2["revision"], ws2["snapshot"]), (200, ws1["revision"], ws1["snapshot"]))

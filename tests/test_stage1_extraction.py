"""Stage 1 comprehensive regression tests for multi-item NL extraction and Notice Diff."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from campus_agent.layers import validate_snapshot_v3
from campus_agent.server import process_post

ROOT = Path(__file__).resolve().parents[1]


def _extract(text: str, reference_date: str | None = "2026-12-12", mode: str = "rules") -> dict:
    return process_post("/api/v3/extract", {"text": text, "reference_date": reference_date, "mode": mode})


def _assert_v3_valid(extracted: dict, ref_time: str = "2026-12-12T10:00:00+08:00") -> dict:
    snap = {
        "schema_version": 3,
        "revision": 0,
        "timezone": "Asia/Shanghai",
        "reference_time": ref_time,
        "sources": [extracted["source"]],
        "daily_window": [{"start": "08:00", "end": "23:00"}] * 7,
        "routines_confirmed": True,
        "routines": [],
        "free_adjustments": [],
        "events": extracted["events"],
        "tasks": extracted["tasks"],
    }
    validate_snapshot_v3(snap)
    return snap


class Stage1ExtractionTests(unittest.TestCase):
    def test_codex_repro_multi_item_and_newline_with_explicit_ref_and_zero_model_calls(self):
        cases = [
            "明天下午三点到四点在图书馆开摄影社例会。明晚八点前提交摄影作业。",
            "明天下午三点到四点在图书馆开摄影社例会\n明晚八点前提交摄影作业",
        ]
        with patch("campus_agent.server.extract_notice", side_effect=AssertionError("rules mode must not call model")):
            for text in cases:
                with self.subTest(text=text):
                    res = _extract(text, reference_date="2026-12-12")
                    _assert_v3_valid(res)
                    self.assertEqual(res["mode"], "rules")
                    self.assertEqual(res["reference_context"]["source"], "explicit")
                    self.assertEqual(res["pending_confirmations"], [])
                    self.assertEqual(
                        [(e["title"], e["start_at"], e["end_at"], e["location"]) for e in res["events"]],
                        [("开摄影社例会", "2026-12-13T15:00:00+08:00", "2026-12-13T16:00:00+08:00", "图书馆")],
                    )
                    self.assertEqual(
                        [(t["title"], t["deadline_at"]) for t in res["tasks"]],
                        [("提交摄影作业", "2026-12-13T20:00:00+08:00")],
                    )
                    self.assertTrue(res["events"][0]["created_at"])
                    self.assertTrue(res["tasks"][0]["created_at"])
                    for item in [*res["events"], *res["tasks"]]:
                        self.assertTrue(any(ev["quote"] in text for ev in item["evidence"]))

    def test_single_and_forwarded_notice_reference_date_policies(self):
        ev_single = _extract("明天下午三点到四点在图书馆开摄影社例会。", "2026-12-12")
        self.assertEqual(ev_single["events"][0]["start_at"], "2026-12-13T15:00:00+08:00")
        tk_single = _extract("明晚八点前提交摄影作业。", "2026-12-12")
        self.assertEqual(tk_single["tasks"][0]["deadline_at"], "2026-12-13T20:00:00+08:00")

        # Forwarded notice without reference_date must NOT guess date, must NOT drop either item, and must NOT leak raw field name
        forwarded = "【摄影社通知】各位同学：\n明天下午三点到四点在图书馆开摄影社例会。明晚八点前提交摄影作业。"
        unresolved = _extract(forwarded, reference_date=None)
        _assert_v3_valid(unresolved)
        self.assertEqual(unresolved["reference_context"]["source"], "unresolved")
        self.assertEqual(len(unresolved["events"]), 1)
        self.assertEqual(len(unresolved["tasks"]), 1)
        self.assertIsNone(unresolved["events"][0]["start_at"])
        self.assertIsNone(unresolved["tasks"][0]["deadline_at"])
        self.assertEqual(unresolved["events"][0]["location"], "图书馆")
        self.assertEqual(unresolved["tasks"][0]["title"], "提交摄影作业")
        self.assertEqual(len(unresolved["pending_confirmations"]), 2)
        for warn in unresolved["warnings"]:
            self.assertNotIn("reference_date", warn)

        # Forwarded old notice with explicit old reference_date anchors cleanly to old date + 1
        old_res = _extract(forwarded, reference_date="2026-11-10")
        self.assertEqual(old_res["events"][0]["start_at"], "2026-11-11T15:00:00+08:00")
        self.assertEqual(old_res["tasks"][0]["deadline_at"], "2026-11-11T20:00:00+08:00")

    def test_cross_sentence_isolation_comma_clauses_and_dateless_preservation(self):
        # Location and deadline of sentence 1 must NOT bleed into sentence 2
        iso = _extract("明天下午三点在图书馆开摄影社例会。后天提交实验报告。", "2026-12-12")
        self.assertEqual(iso["events"][0]["location"], "图书馆")
        self.assertIsNone(iso["tasks"][0]["location"])
        self.assertEqual(iso["tasks"][0]["deadline_at"], "2026-12-14T23:59:00+08:00")

        # Comma-separated clauses inside single sentence share day only when next clause omits date, and respect new date
        comma_same_day = _extract("这周四上午要彩排，下午5点前提交材料", "2026-12-07")
        self.assertEqual(len(comma_same_day["tasks"]), 2)
        self.assertEqual(comma_same_day["tasks"][0]["deadline_at"], "2026-12-10T12:00:00+08:00")
        self.assertEqual(comma_same_day["tasks"][1]["deadline_at"], "2026-12-10T17:00:00+08:00")

        # Timed item + dateless item in same input: dateless item MUST NOT be dropped
        mixed = _extract("明天下午三点在图书馆开摄影社例会。准备摄影展板和器材清单。", "2026-12-12")
        self.assertEqual(len(mixed["events"]), 1)
        self.assertEqual(len(mixed["tasks"]), 1)
        self.assertEqual(mixed["tasks"][0]["title"], "准备摄影展板和器材清单")
        self.assertIsNone(mixed["tasks"][0]["deadline_at"])
        self.assertTrue(mixed["tasks"][0]["evidence"][0]["quote"] in mixed["source"]["text"])

    def test_relative_ranges_cross_midnight_week_month_year_and_multi_deadlines(self):
        # Cross-midnight
        cm1 = _extract("明天晚上11点到凌晨1点机房值班", "2026-12-12")
        self.assertEqual(cm1["events"][0]["start_at"], "2026-12-13T23:00:00+08:00")
        self.assertEqual(cm1["events"][0]["end_at"], "2026-12-14T01:00:00+08:00")
        cm2 = _extract("【通知】2026年12月13日23:00-次日01:00机房值班。", "2026-12-12")
        self.assertEqual(cm2["events"][0]["end_at"], "2026-12-14T01:00:00+08:00")

        # Cross-week, cross-month (月底), cross-year
        cw = _extract("下周一上午9点开组会", "2026-12-12")
        self.assertEqual(cw["events"][0]["start_at"], "2026-12-14T09:00:00+08:00")
        me = _extract("月底前提交年度总结", "2026-12-12")
        self.assertEqual(me["tasks"][0]["deadline_at"], "2026-12-31T23:59:00+08:00")
        cy = _extract("明晚八点前提交跨年晚会稿件", "2026-12-31")
        self.assertEqual(cy["tasks"][0]["deadline_at"], "2027-01-01T20:00:00+08:00")

        # Multi-deadline single notice (Chinese & Arabic numerals)
        multi = _extract(
            "【通知】请于2026年12月15日十二点前提交报名表；12月18日18:00前提交初赛作品；12月20日下午三点半答辩。",
            "2026-12-12",
        )
        self.assertEqual(len(multi["tasks"]), 2)
        self.assertEqual(len(multi["events"]), 1)
        self.assertEqual(multi["tasks"][0]["deadline_at"], "2026-12-15T12:00:00+08:00")
        self.assertEqual(multi["tasks"][1]["deadline_at"], "2026-12-18T18:00:00+08:00")
        self.assertEqual(multi["events"][0]["start_at"], "2026-12-20T15:30:00+08:00")

    def test_negation_and_ambiguous_time_handling(self):
        neg = _extract("明天不用交摄影作业。", "2026-12-12")
        self.assertEqual(neg["events"], [])
        self.assertEqual(neg["tasks"], [])
        self.assertTrue(neg["warnings"])

        amb = _extract("提醒我明晚12点提交报告", "2026-12-12")
        self.assertEqual(len(amb["tasks"]), 1)
        self.assertIsNone(amb["tasks"][0]["deadline_at"])
        self.assertTrue(any("时间待书" in w for w in amb["warnings"]))

    def test_notice_diff_fixes_corrupted_title_respects_user_edits_and_is_idempotent(self):
        base = json.loads((ROOT / "examples/roadshow-photo-club.snapshot.json").read_text(encoding="utf-8"))
        snap = deepcopy(base)
        # Simulate a legacy broken extraction "明提交摄影作业" + a user-edited task title
        snap["sources"].append({"id": "s-legacy", "kind": "pasted_notice", "text": "明晚八点前提交摄影作业", "published_at": None})
        snap["tasks"] = [
            {
                "id": "t-broken",
                "title": "明提交摄影作业",
                "deadline_at": None,
                "estimate_minutes": None,
                "splittable": True,
                "min_block_minutes": None,
                "earliest_start_at": None,
                "priority": None,
                "status": "active",
                "location": None,
                "materials": [],
                "source_id": "s-legacy",
                "evidence": [{"field": "title", "origin": "source_text", "source_id": "s-legacy", "quote": "明晚八点前提交摄影作业"}],
                "notes": [],
                "created_at": "2026-12-11T10:00:00+08:00",
            },
            {
                "id": "t-user",
                "title": "我手动改过的实验报告标题",
                "deadline_at": "2026-12-15T18:00:00+08:00",
                "estimate_minutes": None,
                "splittable": True,
                "min_block_minutes": None,
                "earliest_start_at": None,
                "priority": None,
                "status": "active",
                "location": None,
                "materials": [],
                "source_id": None,
                "evidence": [{"field": "title", "origin": "user_input", "source_id": None, "quote": None}],
                "notes": [],
                "created_at": "2026-12-11T10:00:00+08:00",
            },
        ]
        res = process_post("/api/v3/notice-diff", {
            "snapshot": snap,
            "text": "2026年12月13日20:00前提交摄影作业。我手动改过的实验报告标题改到2026年12月16日20:00前提交。",
            "reference_date": "2026-12-12",
            "range": {"from": "2026-12-07", "to": "2026-12-13"},
            "mode": "rules",
        })
        op_broken = next(op for op in res["operations"] if op["target_id"] == "t-broken")
        self.assertEqual(op_broken["action"], "update")
        self.assertEqual(op_broken["changes"]["title"], {"from": "明提交摄影作业", "to": "提交摄影作业"})
        self.assertEqual(op_broken["changes"]["deadline_at"]["to"], "2026-12-13T20:00:00+08:00")
        updated_tk = next(t for t in res["preview_snapshot"]["tasks"] if t["id"] == "t-broken")
        self.assertEqual(updated_tk["created_at"], "2026-12-11T10:00:00+08:00")

        # Repeating exact same notice on preview_snapshot -> unchanged (no duplicates)
        res_dup = process_post("/api/v3/notice-diff", {
            "snapshot": res["preview_snapshot"],
            "text": "2026年12月13日20:00前提交摄影作业。",
            "reference_date": "2026-12-12",
            "range": {"from": "2026-12-07", "to": "2026-12-13"},
            "mode": "rules",
        })
        self.assertEqual(res_dup["summary"]["added"], 0)
        self.assertEqual(res_dup["summary"]["unchanged"], 1)

        # User-edited field protection check
        res_prot = process_post("/api/v3/notice-diff", {
            "snapshot": snap,
            "text": "实验报告标题改到2026年12月16日20:00前提交。",
            "reference_date": "2026-12-12",
            "range": {"from": "2026-12-14", "to": "2026-12-20"},
            "mode": "rules",
        })
        op_user = next(op for op in res_prot["operations"] if op["target_id"] == "t-user")
        self.assertIn("title", op_user["preserved_user_fields"])
        self.assertNotIn("title", op_user["changes"])
        self.assertEqual(op_user["changes"]["deadline_at"]["to"], "2026-12-16T20:00:00+08:00")


if __name__ == "__main__":
    unittest.main()

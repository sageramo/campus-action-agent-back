"""Stage 1 end-to-end tests for task created_at/first_seen_at schema and cross-week governance carryover."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest

from campus_agent import auth, proactive, storage
from campus_agent.governance import collect_dropped_threads
from campus_agent.layer_import import items_from_rules
from campus_agent.layers import validate_snapshot_v3
from campus_agent.time_utils import get_zone

ROOT = Path(__file__).resolve().parents[1]


class Stage1ContractAndGovernanceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        storage.reset_db_for_tests(Path(self._tmp.name) / "stage1.db")

    def tearDown(self):
        storage.reset_db_for_tests(None)
        self._tmp.cleanup()

    def test_pending_meta_end_to_end_real_import_sync_preservation_and_exit_conditions(self):
        reg = auth.register_user({"email": "contract_e2e@example.edu.cn", "password": "password123"})
        user = reg["user"]
        zone = get_zone()

        ext = items_from_rules("请提交课程报告，截止日期另行通知。", None)
        snap = {
            "schema_version": 3,
            "revision": 0,
            "timezone": "Asia/Shanghai",
            "reference_time": "2026-12-07T09:00:00+08:00",
            "sources": [ext["source"]],
            "daily_window": [{"start": "08:00", "end": "23:00"}] * 7,
            "routines_confirmed": True,
            "routines": [],
            "free_adjustments": [],
            "events": ext["events"],
            "tasks": ext["tasks"],
        }
        # Must validate against updated task-snapshot.v3.schema.json with real created_at present!
        validate_snapshot_v3(snap)
        orig_created = snap["tasks"][0]["created_at"]
        self.assertTrue(orig_created)

        res1 = auth.sync_workspace(user, {"base_revision": 0, "snapshot": snap, "xieyi": {"notes": [], "wishes": [], "goals": []}})
        self.assertEqual(res1["revision"], 1)

        # Even if client tries to send modified/null created_at on edit/resync, backend preserves original created_at
        edited = deepcopy(snap)
        edited["tasks"][0]["title"] = "提交课程报告（已编辑）"
        edited["tasks"][0]["created_at"] = "2099-01-01T00:00:00+08:00"
        res2 = auth.sync_workspace(user, {"base_revision": 1, "snapshot": edited})
        self.assertEqual(res2["revision"], 2)
        ws = auth.get_workspace(user)
        self.assertEqual(ws["snapshot"]["tasks"][0]["created_at"], orig_created)

        created_dt = datetime.fromisoformat(orig_created)
        just_under_48h = (created_dt + timedelta(hours=47, minutes=59)).isoformat()
        exact_48h = (created_dt + timedelta(hours=48)).isoformat()

        ov_before = proactive.get_governance_overview(user, now_iso=just_under_48h)
        self.assertEqual([t for t in ov_before["dropped_threads"] if t["kind"] == "pending_meta"], [])

        ov_exact = proactive.get_governance_overview(user, now_iso=exact_48h)
        all_meta = [t for t in [*ov_exact["dropped_threads"], *ov_exact["carryover_threads"]] if t["kind"] == "pending_meta"]
        self.assertEqual(len(all_meta), 1)

        # Filling deadline_at removes it immediately
        filled = deepcopy(ws["snapshot"])
        filled["tasks"][0]["deadline_at"] = (created_dt + timedelta(days=5)).isoformat()
        auth.sync_workspace(user, {"base_revision": 2, "snapshot": filled})
        ov_filled = proactive.get_governance_overview(user, now_iso=exact_48h)
        self.assertEqual([t for t in [*ov_filled["dropped_threads"], *ov_filled["carryover_threads"]] if t["kind"] == "pending_meta"], [])

        # Completed and cancelled tasks also stay out of pending_meta
        for status in ("completed", "cancelled"):
            st_snap = deepcopy(ws["snapshot"])
            st_snap["tasks"][0]["status"] = status
            ws_now = auth.get_workspace(user)
            auth.sync_workspace(user, {"base_revision": ws_now["revision"], "snapshot": st_snap})
            ov = proactive.get_governance_overview(user, now_iso=exact_48h)
            self.assertEqual([t for t in [*ov["dropped_threads"], *ov["carryover_threads"]] if t["kind"] == "pending_meta"], [])

    def test_legacy_snapshot_without_created_at_records_first_seen_at_once(self):
        reg = auth.register_user({"email": "legacy_task@example.edu.cn", "password": "password123"})
        user = reg["user"]
        legacy = {
            "schema_version": 3,
            "revision": 0,
            "timezone": "Asia/Shanghai",
            "reference_time": "2026-12-07T09:00:00+08:00",
            "sources": [{"id": "s-old", "kind": "pasted_notice", "text": "旧通知正文", "published_at": "2026-10-01T08:00:00+08:00"}],
            "daily_window": [{"start": "08:00", "end": "23:00"}] * 7,
            "routines_confirmed": True,
            "routines": [],
            "free_adjustments": [],
            "events": [],
            "tasks": [{
                "id": "t-legacy",
                "title": "旧版无创建时间待办",
                "deadline_at": None,
                "estimate_minutes": None,
                "splittable": True,
                "min_block_minutes": None,
                "earliest_start_at": None,
                "priority": None,
                "status": "active",
                "location": None,
                "materials": [],
                "source_id": "s-old",
                "evidence": [{"field": "title", "origin": "source_text", "source_id": "s-old", "quote": "旧通知正文"}],
                "notes": [],
            }],
        }
        validate_snapshot_v3(legacy)
        auth.sync_workspace(user, {"base_revision": 0, "snapshot": legacy, "xieyi": {"notes": [], "wishes": [], "goals": []}})
        ws = auth.get_workspace(user)
        tk = ws["snapshot"]["tasks"][0]
        # Does NOT forge created_at or copy source.published_at; sets first_seen_at once
        self.assertIsNone(tk.get("created_at"))
        first_seen = tk["first_seen_at"]
        self.assertTrue(first_seen)

        # Must NOT trigger immediately at first_seen_at (no false 2026-10-01 backdating)
        ov_now = proactive.get_governance_overview(user, now_iso=first_seen)
        self.assertEqual([t for t in [*ov_now["dropped_threads"], *ov_now["carryover_threads"]] if t["kind"] == "pending_meta"], [])

        # Triggers 48h after first_seen_at, and re-sync does not overwrite first_seen_at
        auth.sync_workspace(user, {"base_revision": 1, "snapshot": legacy})
        self.assertEqual(auth.get_workspace(user)["snapshot"]["tasks"][0]["first_seen_at"], first_seen)
        dt_48h = (datetime.fromisoformat(first_seen) + timedelta(hours=48)).isoformat()
        ov_48 = proactive.get_governance_overview(user, now_iso=dt_48h)
        self.assertEqual(len([t for t in [*ov_48["dropped_threads"], *ov_48["carryover_threads"]] if t["kind"] == "pending_meta"]), 1)

    def test_15_day_cross_week_month_year_simulation_for_all_weekdays_and_suppression(self):
        # Create one wish on every day from Mon 2026-12-07 to Sun 2026-12-13, plus goal-aligned & cross-year wishes
        zone = get_zone()
        wishes = []
        for wd in range(7):
            day = datetime(2026, 12, 7, 10, 0, tzinfo=zone) + timedelta(days=wd)
            wishes.append({
                "id": f"w-wd-{wd}",
                "title": f"周{wd+1}建立的草堂灵感",
                "kind": "note",
                "status": "open",
                "createdAt": int(day.timestamp() * 1000),
            })
        wishes.append({
            "id": "w-goal",
            "title": "多智能体论文实验",
            "kind": "note",
            "status": "open",
            "createdAt": int(datetime(2026, 12, 13, 18, 0, tzinfo=zone).timestamp() * 1000),
        })
        xieyi = {
            "goals": [{"id": "g1", "title": "多智能体论文", "done": False}],
            "notes": [{"id": "n-sun", "date": "2026-12-13", "slot": "wan", "title": "周日晚未勾手札", "done": False}],
            "wishes": wishes,
        }
        inbox = [
            {
                "id": "opp-1",
                "kind": "opportunity",
                "status": "unread",
                "title": "周一截止报名",
                "payload": {"suggested_task": {"deadline_at": "2026-12-15T12:00:00+08:00"}},
            }
        ]

        # Sunday 2026-12-13 23:59 -> Mon/Tue wishes (days 0,1) have >=5 days in this_week; Sun note excluded until tomorrow
        sun_end_ms = int(datetime(2026, 12, 13, 23, 59, tzinfo=zone).timestamp() * 1000)
        res_sun = collect_dropped_threads(None, xieyi, inbox, sun_end_ms)
        self.assertEqual(res_sun["summary"]["week_start"], "2026-12-07")
        self.assertIn("dt-wish-w-wd-0", {t["id"] for t in res_sun["this_week"]})
        self.assertIn("dt-wish-w-wd-1", {t["id"] for t in res_sun["this_week"]})
        self.assertIn("dt-catch-opp-1", {t["id"] for t in res_sun["this_week"]})

        # Monday 2026-12-14 00:00 -> new week starts: weekly view moves Sun note + Mon/Tue wishes to carryover; 48h opp stays in this_week
        mon_zero_ms = int(datetime(2026, 12, 14, 0, 0, tzinfo=zone).timestamp() * 1000)
        res_mon = collect_dropped_threads(None, xieyi, inbox, mon_zero_ms)
        self.assertEqual(res_mon["summary"]["week_start"], "2026-12-14")
        self.assertEqual([t["id"] for t in res_mon["this_week"]], ["dt-catch-opp-1"])
        carry_ids_mon = {t["id"] for t in res_mon["carryover"]}
        self.assertIn("dt-note-n-sun", carry_ids_mon)
        self.assertIn("dt-wish-w-wd-0", carry_ids_mon)
        self.assertIn("dt-wish-w-wd-1", carry_ids_mon)

        # Simulate across 15 days through Mon 2026-12-21: EVERY single weekday wish (wd=0..6) reaches >=5 days and surfaces!
        seen_day_triggered: dict[int, int] = {}
        for day_offset in range(15):
            cur_ms = int((datetime(2026, 12, 7, 10, 0, tzinfo=zone) + timedelta(days=day_offset)).timestamp() * 1000)
            res = collect_dropped_threads(None, xieyi, [], cur_ms)
            all_ids = {t["id"]: t for t in [*res["this_week"], *res["carryover"]]}
            for wd in range(7):
                tid = f"dt-wish-w-wd-{wd}"
                if tid in all_ids and wd not in seen_day_triggered:
                    seen_day_triggered[wd] = day_offset
                    self.assertEqual(day_offset - wd, 5)
        self.assertEqual(len(seen_day_triggered), 7, "Every Mon-Sun created wish must trigger at exact day+5")

        # Ignored / snoozed thread suppression survives Monday rollover, without deleting wish
        reg = auth.register_user({"email": "gov_sup@example.edu.cn", "password": "password123"})
        auth.sync_workspace(reg["user"], {"base_revision": 0, "snapshot": None, "xieyi": xieyi})
        ov = proactive.apply_governance_feedback(reg["user"], {"action": "ignore_thread", "thread_id": "dt-wish-w-wd-2", "now": "2026-12-14T10:00:00+08:00"})
        self.assertNotIn("dt-wish-w-wd-2", {t["id"] for t in [*ov["dropped_threads"], *ov["carryover_threads"]]})
        # Cross-year check: wish created 2026-12-29 (Tue) -> visible with age_days=5 on 2027-01-03 (Sun) and moves to carryover on 2027-01-04 (Mon)
        cy_xieyi = {"notes": [], "goals": [], "wishes": [{"id": "w-ny", "title": "跨年复习愿望", "kind": "note", "status": "open", "createdAt": int(datetime(2026, 12, 29, 9, 0, tzinfo=zone).timestamp() * 1000)}]}
        ny_sun = collect_dropped_threads(None, cy_xieyi, [], int(datetime(2027, 1, 3, 12, 0, tzinfo=zone).timestamp() * 1000))
        ny_mon = collect_dropped_threads(None, cy_xieyi, [], int(datetime(2027, 1, 4, 0, 5, tzinfo=zone).timestamp() * 1000))
        self.assertEqual([t["id"] for t in ny_sun["this_week"]], ["dt-wish-w-ny"])
        self.assertEqual(ny_sun["this_week"][0]["age_days"], 5)
        self.assertEqual(ny_mon["this_week"], [])
        self.assertEqual([t["id"] for t in ny_mon["carryover"]], ["dt-wish-w-ny"])


if __name__ == "__main__":
    unittest.main()

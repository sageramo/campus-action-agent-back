"""Deterministic verification of cuc-cli JSON -> Snapshot v3 conversion."""
from __future__ import annotations

import unittest

from campus_agent.cuc_import import convert_cuc_cli_payload
from campus_agent.layers import calendar_snapshot, validate_snapshot_v3


class CucImportTests(unittest.TestCase):
    def test_converts_bundle_and_passes_calendar_snapshot(self) -> None:
        bundle = {
            "current": {
                "term": {"code": "2026-2027-1", "name": "2026-2027学年第一学期"},
                "week": {"number": 14, "weekday": 4, "date": "2026-12-03"},
                "termStart": "2026-08-31",
            },
            "timetable": {
                "periods": [
                    {"index": 1, "name": "第1节", "start": "08:00", "end": "08:45"},
                    {"index": 2, "name": "第2节", "start": "08:50", "end": "09:35"},
                    {"index": 3, "name": "第3节", "start": "09:50", "end": "10:35"},
                    {"index": 4, "name": "第4节", "start": "10:40", "end": "11:25"},
                ],
                "slots": [
                    {
                        "key": "c1-mon-12",
                        "courseName": "高等数学A",
                        "displayName": "高等数学A",
                        "weekday": 1,
                        "startPeriod": 1,
                        "endPeriod": 2,
                        "weeks": [1, 2, 3, 5, 6],  # week 4 skipped -> skip_dates
                        "location": "一教101",
                    },
                    {
                        "key": "c2-wed-34",
                        "courseName": "数据结构",
                        "displayName": "数据结构",
                        "weekday": 3,
                        "startPeriod": 3,
                        "endPeriod": 4,
                        "weeks": [1, 3, 5, 7, 9],  # odd weeks -> week_interval = 2
                        "location": "四教308",
                    },
                ],
            },
            "todos": {
                "items": [
                    {
                        "id": 9001,
                        "courseId": 11,
                        "courseName": "数据结构",
                        "title": "第三次上机实验报告",
                        "type": "homework",
                        "endTime": "2026-12-08 23:59:00",
                        "isLocked": False,
                    },
                    {
                        "id": 9002,
                        "courseId": 12,
                        "courseName": "数字逻辑",
                        "title": "已截止实验",
                        "type": "homework",
                        "endTime": "2026-11-20T23:59:00+08:00",
                        "isLocked": True,
                    },
                ]
            },
            "exams": {
                "items": [
                    {
                        "id": 301,
                        "courseName": "高等数学A",
                        "title": "期中测验",
                        "startTime": "2026-12-10T14:00:00+08:00",
                        "endTime": "2026-12-10T16:00:00+08:00",
                        "location": "博学楼B201",
                        "isClosed": False,
                    }
                ]
            },
        }
        res = convert_cuc_cli_payload(bundle)
        self.assertEqual(res["term_start"], "2026-08-31")
        self.assertEqual(res["summary"]["routines"], 2)
        self.assertEqual(res["summary"]["tasks"], 1)
        self.assertEqual(res["summary"]["events"], 1)
        self.assertEqual(len(res["summary"]["skipped"]), 1)

        r_math, r_ds = res["routines"]
        self.assertEqual(r_math["start"], "08:00")
        self.assertEqual(r_math["end"], "09:35")
        self.assertEqual(r_math["week_interval"], 1)
        # Week 4 Monday of 2026-08-31 term is 2026-09-21
        self.assertEqual(r_math["skip_dates"], ["2026-09-21"])
        self.assertEqual(r_ds["week_interval"], 2)

        task = res["tasks"][0]
        self.assertEqual(task["id"], "cuc-lms-9001")
        self.assertIsNone(task["estimate_minutes"])
        self.assertEqual(task["deadline_at"], "2026-12-08T23:59:00+08:00")

        snap = {
            "schema_version": 3,
            "revision": 1,
            "timezone": "Asia/Shanghai",
            "reference_time": "2026-12-03T18:00:00+08:00",
            "sources": [res["source"]],
            "daily_window": None,
            "routines_confirmed": True,
            "routines": res["routines"],
            "free_adjustments": [],
            "events": res["events"],
            "tasks": res["tasks"],
        }
        validate_snapshot_v3(snap)
        cal = calendar_snapshot({"snapshot": snap})
        self.assertIn("layers", cal)

    def test_single_raw_lms_todo_json_auto_detected(self) -> None:
        raw_todos = {
            "items": [
                {
                    "id": 77,
                    "courseName": "计算机网络",
                    "title": "Wireshark 抓包分析",
                    "endTime": "2026-12-12T20:00:00Z",
                    "isLocked": False,
                }
            ],
            "total": 1,
        }
        res = convert_cuc_cli_payload(raw_todos)
        self.assertEqual(res["summary"]["routines"], 0)
        self.assertEqual(res["summary"]["tasks"], 1)
        self.assertEqual(res["tasks"][0]["deadline_at"], "2026-12-13T04:00:00+08:00")


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

from campus_agent import proactive
from campus_agent.governance import (
    HARD_GATES,
    compute_interruption_cost,
    detect_dropped_threads,
    evaluate_interruption_gate,
    explain_entry_score,
    record_trust_outcome,
    set_trust_level,
    trust_status,
)
from campus_agent.server import CampusAgentHandler
from campus_agent.storage import reset_db_for_tests

ROOT = Path(__file__).resolve().parents[1]


class QuietHandler(CampusAgentHandler):
    def log_message(self, *args):
        pass


class GovernanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        reset_db_for_tests(Path(cls.tmpdir.name) / "gov.db")
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.sent = []
        proactive._PUSH_SENDER = lambda url, body: cls.sent.append((url, json.loads(body)))

    @classmethod
    def tearDownClass(cls):
        proactive._PUSH_SENDER = None
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        reset_db_for_tests(None)
        cls.tmpdir.cleanup()

    def req(self, method, path, payload=None, token=None):
        hdrs = {}
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        if body is not None:
            hdrs["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=8)
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw)
        finally:
            conn.close()

    def test_interruption_cost_and_quiet_gate(self):
        snap = {
            "daily_window": [{"weekdays": [1, 2, 3, 4, 5, 6, 7], "start": "08:00", "end": "23:00"}],
            "routines": [{"title": "高数课", "weekdays": [3], "start": "10:00", "end": "11:40", "from": "2026-11-01"}],
        }
        focus = {"common_windows": {"weekday": {"enabled": True, "start": "19:00", "end": "21:00"}}}

        # During class (10:30 Wed): cost = 75 -> opportunity (score 65) is quiet_deferred, <=45m deadline ALWAYS interrupts
        ms_class = int(proactive._instant("2026-11-25T10:30:00+08:00", "t").timestamp() * 1000)
        c = compute_interruption_cost(snap, focus, ms_class)
        self.assertGreaterEqual(c["cost"], 75)

        g_opp = evaluate_interruption_gate({"kind": "opportunity", "title": "竞赛", "score": 65}, snapshot=snap, focus=focus, governance={"quiet_mode": "balanced"}, now_ms=ms_class)
        self.assertEqual(g_opp["decision"], "defer_to_digest")

        g_urgent = evaluate_interruption_gate({"kind": "reminder", "title": "提交作业", "minutes_left": 30}, snapshot=snap, focus=focus, governance={"quiet_mode": "strict"}, now_ms=ms_class)
        self.assertEqual(g_urgent["decision"], "interrupt")

        # Strict mode raises threshold during free time for low-urgency items
        ms_free = int(proactive._instant("2026-11-25T15:00:00+08:00", "t").timestamp() * 1000)
        g_open = evaluate_interruption_gate({"kind": "opportunity", "title": "讲座", "score": 25}, snapshot=snap, focus=focus, governance={"quiet_mode": "open"}, now_ms=ms_free)
        g_strict = evaluate_interruption_gate({"kind": "opportunity", "title": "讲座", "score": 25}, snapshot=snap, focus=focus, governance={"quiet_mode": "strict"}, now_ms=ms_free)
        self.assertEqual(g_open["decision"], "interrupt")
        self.assertNotEqual(g_strict["decision"], "interrupt")

    def test_legible_scoring_and_muted_keywords(self):
        entry = {"title": "嵌入式机器人算法竞赛招新", "summary": "面向大三本科生"}
        prof = {"major": "智能科学与技术", "primary_goals": ["机器人视觉"], "interests": ["具身智能"]}
        res = explain_entry_score(entry, ["竞赛"], prof, ["机器人竞赛"], muted_keywords=[])
        self.assertTrue(res["passed"])
        self.assertTrue(any("(+45)" in r for r in res["reasons"]))

        blocked = explain_entry_score(entry, ["竞赛"], prof, [], muted_keywords=["招新"])
        self.assertFalse(blocked["passed"])
        self.assertIn("招新", blocked["filter_reason"])

    def test_graduated_trust_ladder_and_hard_gates(self):
        gov = {}
        # Cannot jump to L2 with <5 accepts
        with self.assertRaises(ValueError):
            set_trust_level(gov, "light_todo", 2)
        for _ in range(5):
            gov = record_trust_outcome(gov, "light_todo", "accept")
        st = trust_status(gov)
        self.assertTrue(st["categories"]["light_todo"]["eligible_l2"])
        self.assertEqual(st["hard_gates"], HARD_GATES)
        gov = set_trust_level(gov, "light_todo", 2)
        self.assertEqual(gov["trust"]["categories"]["light_todo"]["level"], 2)

        # Undo immediately demotes back to L1
        gov = record_trust_outcome(gov, "light_todo", "undo")
        self.assertEqual(gov["trust"]["categories"]["light_todo"]["level"], 1)
        self.assertFalse(trust_status(gov)["categories"]["light_todo"]["eligible_l2"])

    def test_dropped_threads_in_app_detection(self):
        now_iso = "2026-11-29T16:00:00+08:00"
        now_ms = int(proactive._instant(now_iso, "t").timestamp() * 1000)
        snap = {
            "tasks": [
                {"id": "t_old", "title": "补全实验签字", "status": "active", "deadline_at": None, "created_at": "2026-11-24T10:00:00+08:00", "notes": []},
            ]
        }
        xieyi = {
            "goals": [{"id": "g1", "title": "多智能体论文", "horizon": "month", "done": False}],
            "notes": [{"id": "n1", "date": "2026-11-27", "slot": "chen", "title": "发实验邮件", "done": False}],
            "wishes": [{"id": "w1", "title": "多智能体论文实验复现", "kind": "note", "status": "open", "createdAt": now_ms - 2 * 86_400_000}],
        }
        inbox = [
            {
                "id": "inb-1",
                "kind": "opportunity",
                "status": "unread",
                "title": "大创中期答辩报名",
                "payload": {"suggested_task": {"deadline_at": "2026-11-30T18:00:00+08:00"}},
            }
        ]
        threads = detect_dropped_threads(snap, xieyi, inbox, now_ms)
        kinds = {t["kind"] for t in threads}
        self.assertEqual(kinds, {"urgent_catch", "stale_handnote", "pending_meta", "dormant_wish"})

        # Migrated personal/slotted tasks in snapshot.tasks are also surfaced cleanly as stale_handnote
        snap_personal = {
            "tasks": [{
                "id": "pt-1",
                "title": "核对组会PPT",
                "status": "active",
                "earliest_start_at": "2026-11-27T06:00:00+08:00",
                "deadline_at": "2026-11-27T12:00:00+08:00",
                "notes": ["个人任务"],
            }]
        }
        p_threads = detect_dropped_threads(snap_personal, {"slots": {"pt-1": "chen"}}, [], now_ms)
        self.assertEqual([t["kind"] for t in p_threads], ["stale_handnote"])
        self.assertEqual(p_threads[0]["ref_id"], "pt-1")

    def test_dropped_threads_excludes_previous_weeks(self):
        mon_ms = int(proactive._instant("2026-12-07T15:30:00+08:00", "now").timestamp() * 1000)
        prev_snap = {
            "tasks": [
                {"id": "old-meta", "title": "上周缺截止任务", "status": "active", "deadline_at": None, "created_at": "2026-12-04T10:00:00+08:00", "notes": []},
                {"id": "old-pt", "title": "上周日个人任务", "status": "active", "earliest_start_at": "2026-12-06T09:00:00+08:00", "deadline_at": "2026-12-06T12:00:00+08:00", "notes": ["个人"]},
            ]
        }
        prev_xieyi = {
            "goals": [{"id": "g1", "title": "信号与系统期末复习", "done": False}],
            "notes": [{"id": "old-n", "date": "2026-12-06", "slot": "chen", "title": "周日未勾手札", "done": False}],
            "wishes": [
                {"id": "old-w1", "title": "cpp期末项目", "kind": "note", "status": "open", "createdAt": int(proactive._instant("2026-11-30T10:00:00+08:00", "w1").timestamp() * 1000)},
                {"id": "old-w2", "title": "信号与系统期末复习笔记", "kind": "note", "status": "open", "createdAt": int(proactive._instant("2026-12-05T10:00:00+08:00", "w2").timestamp() * 1000)},
            ],
            "slots": {"old-pt": "chen"},
        }
        inbox = [
            {"id": "up-1", "kind": "opportunity", "status": "unread", "title": "本周即将截止机会", "payload": {"suggested_task": {"deadline_at": "2026-12-08T18:00:00+08:00"}}},
        ]
        mon_threads = detect_dropped_threads(prev_snap, prev_xieyi, inbox, mon_ms)
        self.assertEqual([t["ref_id"] for t in mon_threads], ["up-1"])

        sun_ms = int(proactive._instant("2026-12-13T16:00:00+08:00", "sun").timestamp() * 1000)
        mixed_snap = {
            "tasks": prev_snap["tasks"] + [
                {"id": "cur-meta", "title": "本周周二缺截止任务", "status": "active", "deadline_at": None, "created_at": "2026-12-08T10:00:00+08:00", "notes": []},
            ]
        }
        mixed_xieyi = {
            **prev_xieyi,
            "notes": prev_xieyi["notes"] + [{"id": "cur-n", "date": "2026-12-10", "slot": "chen", "title": "周四未勾手札", "done": False}],
            "wishes": [
                {"id": "prev-edge-w", "title": "上周最后时刻拾遗", "kind": "note", "status": "open", "createdAt": int(proactive._instant("2026-12-06T23:59:00+08:00", "pw").timestamp() * 1000)},
                {"id": "cur-w", "title": "周一新建拾遗", "kind": "note", "status": "open", "createdAt": int(proactive._instant("2026-12-07T00:00:00+08:00", "cw").timestamp() * 1000)},
            ],
        }
        sun_threads = detect_dropped_threads(mixed_snap, mixed_xieyi, [], sun_ms)
        self.assertEqual({t["ref_id"] for t in sun_threads}, {"cur-meta", "cur-n", "cur-w"})

    def test_governance_api_audit_rescue_and_reach_quiet_suppression(self):
        st, reg = self.req("POST", "/api/v3/auth/register", {"email": "gov@example.edu.cn", "password": "password123"})
        self.assertEqual(st, 200)
        token = reg["token"]

        snap = json.loads((ROOT / "examples/roadshow-capacity-shortage.snapshot.json").read_text(encoding="utf-8"))
        # Pin a deadline at 15:30 while 14:00-15:00 routine/event or night window triggers quiet deferral in strict mode
        snap["tasks"][0]["deadline_at"] = "2026-11-25T16:30:00+08:00"
        self.req("POST", "/api/v3/workspace/sync", {"base_revision": 0, "snapshot": snap, "xieyi": {}}, token=token)
        self.req("POST", "/api/v3/reach/settings", {"webhook_url": "https://sctapi.ftqq.com/SCTgov.send"}, token=token)
        st, _ = self.req("POST", "/api/v3/agent/governance/feedback", {"action": "set_quiet_mode", "mode": "strict"}, token=token)
        self.assertEqual(st, 200)

        # Filtered audit during sensing + rescue back to inbox
        xml = """<?xml version="1.0"?><rss version="2.0"><channel>
          <item><title>智能体多机器人学术竞赛通知</title><link>https://example.edu.cn/1</link><description>12月1日截止</description></item>
          <item><title>后勤物业水电维修</title><link>https://example.edu.cn/2</link><description>明日停水</description></item>
        </channel></rss>"""
        proactive.create_subscription({"id": reg["user"]["id"]}, {"name": "学院网", "url": "https://example.edu.cn/rss", "kind": "rss", "keywords": ["竞赛"]})
        res = proactive.sense_user_subscriptions({"id": reg["user"]["id"]}, fetcher=lambda _u: xml, now_iso="2026-11-25T14:00:00+08:00")
        self.assertEqual(res["created"], 1)

        st, ov = self.req("GET", "/api/v3/agent/governance", token=token)
        self.assertEqual(st, 200)
        audit = ov["governance"]["filtered_audit"]
        self.assertTrue(any("水电维修" in a["title"] for a in audit))
        target_id = next(a["id"] for a in audit if "水电维修" in a["title"])

        # Rescue item -> moves out of audit and into inbox
        st, ov2 = self.req("POST", "/api/v3/agent/governance/feedback", {"action": "rescue", "audit_id": target_id}, token=token)
        self.assertEqual(st, 200)
        self.assertFalse(any(a["id"] == target_id for a in ov2["governance"]["filtered_audit"]))
        st, inbox_res = self.req("GET", "/api/v3/agent/inbox", token=token)
        self.assertTrue(any("水电维修" in i["title"] for i in inbox_res["items"]))

        # Mute & unmute keyword
        st, ov3 = self.req("POST", "/api/v3/agent/governance/feedback", {"action": "mute", "keyword": "停水"}, token=token)
        self.assertIn("停水", ov3["governance"]["muted_keywords"])
        st, ov4 = self.req("POST", "/api/v3/agent/governance/feedback", {"action": "unmute", "keyword": "停水"}, token=token)
        self.assertNotIn("停水", ov4["governance"]["muted_keywords"])

        # Trust recording via API
        for _ in range(5):
            st, tr = self.req("POST", "/api/v3/agent/governance/trust", {"action": "record", "category": "goal_cloud", "outcome": "accept"}, token=token)
            self.assertEqual(st, 200)
        st, tr2 = self.req("POST", "/api/v3/agent/governance/trust", {"action": "set_level", "category": "goal_cloud", "level": 2}, token=token)
        self.assertEqual(st, 200)
        self.assertEqual(tr2["trust"]["categories"]["goal_cloud"]["level"], 2)


if __name__ == "__main__":
    unittest.main()

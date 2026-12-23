"""Full-stack tests for auth, cloud workspace sync, memory/feedback (01/07), goal decomposition (02),
scenario simulation (06), proactive RSS/HTML sensing + SSRF protection (04), cron & weekly report (08).
"""
import http.client
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone

from campus_agent.agent_core import decompose_goal, generate_weekly_report, recompute_feedback_metrics, simulate_scenarios
from campus_agent.proactive import create_subscription, list_inbox, resolve_inbox_item, run_cron_tick, validate_public_url
from campus_agent.server import CampusAgentHandler
from campus_agent.storage import reset_db_for_tests

# 七日学休统计按「今天往前 7 天」算，记录日期不能钉死（钉死的日期过一周就出窗口）
_RECENT = (datetime.now(timezone(timedelta(hours=8))) - timedelta(days=1)).date().isoformat()

ROOT = Path(__file__).resolve().parents[1]


class QuietHandler(CampusAgentHandler):
    def log_message(self, *args):
        pass


class AgentPlatformTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        reset_db_for_tests(Path(cls.tmpdir.name) / "test_sixu.db")
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        reset_db_for_tests(None)
        cls.tmpdir.cleanup()

    def req(self, method, path, payload=None, token=None, headers=None):
        hdrs = dict(headers or {})
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        if body is not None:
            hdrs["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=8)
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            data = json.loads(raw) if resp.getheader("Content-Type", "").startswith("application/json") else raw
            return resp.status, data
        finally:
            conn.close()

    def test_auth_cloud_sync_memory_and_feedback_loop(self):
        snap = json.loads((ROOT / "examples/roadshow-photo-club.snapshot.json").read_text(encoding="utf-8"))
        st, reg = self.req("POST", "/api/v3/auth/register", {
            "email": "amo@example.edu.cn",
            "password": "password123",
            "display_name": "Amo",
        })
        self.assertEqual(st, 200)
        token = reg["token"]
        self.assertEqual(reg["user"]["email"], "amo@example.edu.cn")

        # Duplicate email rejected
        st_dup, _ = self.req("POST", "/api/v3/auth/register", {"email": "amo@example.edu.cn", "password": "password123"})
        self.assertEqual(st_dup, 409)

        # Profile + long-term memory update
        st_prof, prof_res = self.req("POST", "/api/v3/agent/profile", {
            "major": "智能科学与技术",
            "grade": "大三",
            "stage": "备战保研与科研产出",
            "primary_goals": ["复杂网络科研论文", "多智能体协同"],
            "interests": ["具身智能", "机器人视觉"],
            "preferred_focus_slots": ["chen", "bu"],
            "memory_facts": [{"text": "工作日晚上9点后效率显著下降", "category": "habit", "confirmed": True}],
        }, token=token)
        self.assertEqual(st_prof, 200)
        self.assertEqual(prof_res["profile"]["major"], "智能科学与技术")

        # Clearing rhythm slots & flag persists as empty (never reverts to chen/bu)
        st_clear, clear_res = self.req("POST", "/api/v3/agent/profile", {
            "preferred_focus_slots": [],
            "rhythm_customized": False,
            "constraints": "",
        }, token=token)
        self.assertEqual(st_clear, 200)
        self.assertEqual(clear_res["profile"]["preferred_focus_slots"], [])
        self.assertEqual(clear_res["profile"]["rhythm_customized"], False)

        # Sync workspace with 28d focus logs + optimism calibration -> computes alignment & recommendations
        xieyi = {
            "mode": "gongbi",
            "goalTab": "week",
            "goals": [{"id": "xg-1", "horizon": "week", "periodKey": "2026-W48", "title": "复杂网络科研论文推导", "done": False}],
            "logs": [
                {"id": "xl-1", "kind": "study", "title": "复杂网络科研论文阅读", "minutes": 90, "date": _RECENT},
                {"id": "xl-2", "kind": "leisure", "title": "散步", "minutes": 30, "date": _RECENT},
            ],
        }
        cal = [{"title": "实验报告", "estimated_minutes": 30, "actual_minutes": 48}]
        st_sync, sync1 = self.req("POST", "/api/v3/workspace/sync", {
            "base_revision": 0,
            "snapshot": snap,
            "xieyi": xieyi,
            "focus": {"windows": [], "states": [], "marks": {}},
            "calibration": cal,
            "memory": {},
        }, token=token)
        self.assertEqual(st_sync, 200)
        self.assertEqual(sync1["revision"], 1)
        self.assertEqual(sync1["feedback"]["study_7d_minutes"], 90)
        self.assertEqual(sync1["feedback"]["goal_alignment_pct"], 100)
        self.assertEqual(sync1["feedback"]["optimism_factor"], 1.6)

        # Optimistic concurrency conflict returns 409 when base_revision lags
        st_conflict, conflict_body = self.req("POST", "/api/v3/workspace/sync", {
            "base_revision": 0,
            "snapshot": snap,
            "xieyi": xieyi,
        }, token=token)
        self.assertEqual(st_conflict, 409)
        self.assertEqual(conflict_body["code"], "workspace_conflict")
        self.assertEqual(conflict_body["server_workspace"]["revision"], 1)

        # Workspace round-trip & /me check
        st_ws, ws_data = self.req("GET", "/api/v3/workspace", token=token)
        self.assertEqual((st_ws, ws_data["revision"]), (200, 1))
        self.assertEqual(ws_data["xieyi"]["goals"][0]["title"], "复杂网络科研论文推导")

        st_me, me = self.req("GET", "/api/v3/auth/me", token=token)
        self.assertEqual((st_me, me["workspace_revision"]), (200, 1))

        # Logout revokes session
        st_out, _ = self.req("POST", "/api/v3/auth/logout", {}, token=token)
        self.assertEqual(st_out, 200)
        st_after, _ = self.req("GET", "/api/v3/auth/me", token=token)
        self.assertEqual(st_after, 401)

    def test_goal_decomposition_and_scenario_simulation(self):
        snap = json.loads((ROOT / "examples/roadshow-photo-club.snapshot.json").read_text(encoding="utf-8"))
        # Goal feasible
        st_ok, dec_ok = self.req("POST", "/api/v3/agent/decompose-goal", {
            "goal_title": "完成三维视觉复现基线",
            "horizon": "month",
            "weekly_hours_hint": 4,
            "snapshot": snap,
            "now": snap["reference_time"],
        })
        self.assertEqual(st_ok, 200)
        self.assertTrue(dec_ok["feasible"])
        self.assertGreaterEqual(len(dec_ok["milestones"]), 4)

        # Goal impossible overload (60h = 3600m > 3380m available)
        st_over, dec_over = self.req("POST", "/api/v3/agent/decompose-goal", {
            "goal_title": "一周刷完三门全套竞赛课",
            "horizon": "week",
            "weekly_hours_hint": 60,
            "snapshot": snap,
            "now": snap["reference_time"],
        })
        self.assertEqual(st_over, 200)
        self.assertFalse(dec_over["feasible"])
        self.assertIn("还差", dec_over["verdict"])
        self.assertTrue(all(step["week_offset"] == 0 for step in dec_over["milestones"]), "周志的几步都在本周")
        self.assertTrue(dec_over["milestones"][0]["title"].endswith("翻一遍目录，挑出要学的"))

        # Scenario comparison (06)
        st_sim, sim = self.req("POST", "/api/v3/agent/simulate", {
            "snapshot": snap,
            "now": snap["reference_time"],
            "scenarios": [
                {"id": "a", "title": "每周 3 小时轻度科研跟进", "weekly_hours": 3, "preferred_slot": "bu"},
                {"id": "b", "title": "每周 60 小时极限备赛", "weekly_hours": 60, "preferred_slot": "chen"},
            ],
        })
        self.assertEqual(st_sim, 200)
        self.assertEqual(len(sim["results"]), 2)
        self.assertTrue(sim["results"][0]["feasible"])
        self.assertFalse(sim["results"][1]["feasible"])
        self.assertGreater(sim["results"][1]["shortfall_minutes"], 0)

    def test_ssrf_guard_proactive_sensing_cron_and_weekly_report(self):
        # SSRF blocks loopback, metadata, private LAN, file scheme
        for bad in ("http://127.0.0.1:8765/admin", "http://169.254.169.254/latest/meta-data", "http://192.168.1.5/feed", "http://localhost/x", "file:///etc/passwd"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_public_url(bad, verify_dns=False)

        # Register dedicated user for proactive flow
        st_reg, reg = self.req("POST", "/api/v3/auth/register", {"email": "radar@example.edu.cn", "password": "secret99"})
        self.assertEqual(st_reg, 200)
        token = reg["token"]
        user = reg["user"]
        self.req("POST", "/api/v3/agent/profile", {"major": "人工智能", "primary_goals": ["具身智能科研"]}, token=token)

        # Invalid private subscription fails over HTTP
        st_bad_sub, _ = self.req("POST", "/api/v3/agent/subscriptions", {"name": "内网", "url": "http://127.0.0.1:9000/rss", "kind": "rss"}, token=token)
        self.assertEqual(st_bad_sub, 400)

        # Valid public subscription created
        st_sub, sub = self.req("POST", "/api/v3/agent/subscriptions", {
            "name": "计算机学院通知",
            "url": "https://cs.example.edu.cn/notices.xml",
            "kind": "rss",
            "keywords": ["具身智能", "竞赛"],
        }, token=token)
        self.assertEqual(st_sub, 200)

        rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>院系通知</title>
          <item><title>关于举办大学生智能体与具身智能竞赛报名的通知</title><link>https://cs.example.edu.cn/n1</link><description>请于2026年12月5日18:00前提交报名表。</description></item>
          <item><title>校医院体检时间调整</title><link>https://cs.example.edu.cn/n2</link><description>无关琐事</description></item>
        </channel></rss>"""

        tick1 = run_cron_tick(job="sense", user=user, fetcher=lambda _u: rss_xml, now_iso="2026-11-29T18:00:00+08:00")
        self.assertEqual(tick1["opportunities_created"], 1)
        # Re-running same feed deduplicates cleanly
        tick2 = run_cron_tick(job="sense", user=user, fetcher=lambda _u: rss_xml, now_iso="2026-11-29T19:00:00+08:00")
        self.assertEqual(tick2["opportunities_created"], 0)

        # Weekly report generation + inbox persistence
        tick_rep = run_cron_tick(job="weekly_report", user=user, now_iso="2026-11-29T20:00:00+08:00")
        self.assertEqual(tick_rep["weekly_reports_created"], 1)

        st_inb, inb = self.req("GET", "/api/v3/agent/inbox", token=token)
        self.assertEqual(st_inb, 200)
        self.assertEqual(len(inb["items"]), 2)
        opp = next(i for i in inb["items"] if i["kind"] == "opportunity")
        self.assertEqual(opp["payload"]["suggested_task"]["deadline_at"], "2026-12-05T18:00:00+08:00")

        # Resolve inbox item over HTTP
        st_res, res = self.req("POST", f"/api/v3/agent/inbox/{opp['id']}/resolve", {"action": "accept"}, token=token)
        self.assertEqual((st_res, res["status"]), (200, "accepted"))

        # Delete subscription over HTTP
        st_del, _ = self.req("DELETE", f"/api/v3/agent/subscriptions/{sub['id']}", token=token)
        self.assertEqual(st_del, 200)

    def test_change_password_and_session_revocation(self):
        st_reg, reg1 = self.req("POST", "/api/v3/auth/register", {
            "email": "pwuser@example.edu.cn",
            "password": "oldpassword1",
            "display_name": "PwUser",
        })
        self.assertEqual(st_reg, 200)
        token1 = reg1["token"]

        st_login2, login2 = self.req("POST", "/api/v3/auth/login", {
            "email": "pwuser@example.edu.cn",
            "password": "oldpassword1",
        })
        self.assertEqual(st_login2, 200)
        token2 = login2["token"]

        # Unauthenticated rejected
        st_unauth, _ = self.req("POST", "/api/v3/auth/change-password", {
            "current_password": "oldpassword1",
            "new_password": "newpassword2",
        })
        self.assertEqual(st_unauth, 401)

        # Wrong current password rejected
        st_bad, _ = self.req("POST", "/api/v3/auth/change-password", {
            "current_password": "wrongpassword",
            "new_password": "newpassword2",
        }, token=token1)
        self.assertEqual(st_bad, 401)

        # Short new password rejected
        st_short, _ = self.req("POST", "/api/v3/auth/change-password", {
            "current_password": "oldpassword1",
            "new_password": "123",
        }, token=token1)
        self.assertEqual(st_short, 400)

        # Same password rejected
        st_same, _ = self.req("POST", "/api/v3/auth/change-password", {
            "current_password": "oldpassword1",
            "new_password": "oldpassword1",
        }, token=token1)
        self.assertEqual(st_same, 400)

        # Successful change keeps current session and revokes other sessions
        st_ok, res_ok = self.req("POST", "/api/v3/auth/change-password", {
            "current_password": "oldpassword1",
            "new_password": "newpassword2",
        }, token=token1)
        self.assertEqual(st_ok, 200)
        self.assertTrue(res_ok["ok"])

        st_me1, _ = self.req("GET", "/api/v3/auth/me", token=token1)
        self.assertEqual(st_me1, 200)
        st_me2, _ = self.req("GET", "/api/v3/auth/me", token=token2)
        self.assertEqual(st_me2, 401)

        st_old_login, _ = self.req("POST", "/api/v3/auth/login", {
            "email": "pwuser@example.edu.cn",
            "password": "oldpassword1",
        })
        self.assertEqual(st_old_login, 401)
        st_new_login, _ = self.req("POST", "/api/v3/auth/login", {
            "email": "pwuser@example.edu.cn",
            "password": "newpassword2",
        })
        self.assertEqual(st_new_login, 200)

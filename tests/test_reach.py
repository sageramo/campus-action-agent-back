"""触达（UI .114）：日历订阅 webcal、手机推送（多格式 webhook）、早报与临近提醒、设置与口令作废。"""
import http.client
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest

from campus_agent import proactive, reach
from campus_agent.server import CampusAgentHandler
from campus_agent.storage import reset_db_for_tests

ROOT = Path(__file__).resolve().parents[1]
NOW = "2026-11-25T14:00:00+08:00"


def ms(iso):
    from datetime import datetime
    return int(datetime.fromisoformat(iso).timestamp() * 1000)


class QuietHandler(CampusAgentHandler):
    def log_message(self, *args):
        pass


class ReachUnitTests(unittest.TestCase):
    def test_feed_token_round_trip_and_tamper(self):
        token = reach.feed_token("usr_abc", 2)
        self.assertEqual(reach.parse_feed_token(token), ("usr_abc", 2))
        self.assertIsNone(reach.parse_feed_token(token[:-1] + ("0" if token[-1] != "0" else "1")))
        self.assertIsNone(reach.parse_feed_token(token.replace(".2.", ".3.")))
        self.assertIsNone(reach.parse_feed_token("garbage"))

    def test_ics_feed_has_deadline_routine_and_alarms(self):
        snap = json.loads((ROOT / "examples/roadshow-capacity-shortage.snapshot.json").read_text(encoding="utf-8"))
        text, counts = reach.ics_feed(snap, now_ms=ms(NOW), lead=30)
        self.assertTrue(text.startswith("BEGIN:VCALENDAR\r\n"))
        self.assertIn("SUMMARY:截止｜写实验报告", text)
        self.assertIn("TRIGGER;RELATED=END:-PT30M", text)
        self.assertIn("RRULE:FREQ=WEEKLY;INTERVAL=1;BYDAY=WE;WKST=MO", text)
        self.assertIn("REFRESH-INTERVAL;VALUE=DURATION:PT1H", text)
        self.assertEqual(counts["deadlines"], 1)
        self.assertEqual(counts["routines"], 1)
        for line in text.split("\r\n"):
            self.assertLessEqual(len(line.encode("utf-8")), 75, line)

    def test_push_body_matches_each_provider(self):
        def body(url):
            return json.loads(reach.push_body(url, "标题", "正文"))
        self.assertEqual(body("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x")["msgtype"], "markdown")
        self.assertEqual(body("https://open.feishu.cn/open-apis/bot/v2/hook/x")["msg_type"], "text")
        self.assertEqual(body("https://oapi.dingtalk.com/robot/send?access_token=x")["msgtype"], "text")
        self.assertEqual(body("https://sctapi.ftqq.com/SCTxxx.send"), {"title": "标题", "desp": "正文"})
        self.assertEqual(body("https://api.day.app/KEY")["group"], "司序")
        self.assertEqual(body("https://example.org/hook")["source"], "司序")

    def test_digest_and_soon(self):
        snap = {"tasks": [{"id": "t1", "title": "交实验报告", "status": "active", "deadline_at": "2026-11-25T16:00:00+08:00"},
                          {"id": "t2", "title": "大创中期", "status": "active", "deadline_at": "2026-11-26T12:00:00+08:00"}],
                "events": [{"id": "e1", "title": "组会", "start_at": "2026-11-25T19:00:00+08:00", "location": "实验楼 302"}]}
        title, text = reach.daily_digest(snap, ms("2026-11-25T07:10:00+08:00"))
        self.assertIn("今日安排", title)
        self.assertIn("16:00 截止 交实验报告", text)
        self.assertIn("19:00 开始 组会（实验楼 302）", text)
        self.assertIn("明天截止：大创中期", text)
        soon = reach.soon_items(snap, ms(NOW))
        self.assertEqual([t["id"] for t in soon], ["t1"])
        self.assertEqual(reach.soon_text(soon[0], ms(NOW))[0], "交实验报告 · 还有 2 小时截止")
        self.assertIsNone(reach.daily_digest({"tasks": []}, ms(NOW)))

    def test_deliver_reports_provider_errors(self):
        def refuse(url, body):
            raise ValueError("invalid webhook url（93000）")
        ok, err = reach.deliver("https://qyapi.weixin.qq.com/x", "t", "b", sender=refuse)
        self.assertFalse(ok)
        self.assertIn("93000", err)
        self.assertEqual(reach.deliver("", "t", "b"), (False, "还没有设置推送地址"))


class ReachApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        reset_db_for_tests(Path(cls.tmpdir.name) / "reach.db")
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
            raw = resp.read()
            ctype = resp.getheader("Content-Type", "")
            return resp.status, (json.loads(raw) if ctype.startswith("application/json") else raw.decode("utf-8")), ctype
        finally:
            conn.close()

    def test_feed_settings_push_and_cron(self):
        st, reg, _ = self.req("POST", "/api/v3/auth/register", {"email": "reach@example.edu.cn", "password": "password123"})
        self.assertEqual(st, 200)
        token = reg["token"]
        snap = json.loads((ROOT / "examples/roadshow-capacity-shortage.snapshot.json").read_text(encoding="utf-8"))
        snap["tasks"][0]["deadline_at"] = "2026-11-25T16:00:00+08:00"
        st, _, _ = self.req("POST", "/api/v3/workspace/sync", {"base_revision": 0, "snapshot": snap, "xieyi": {}}, token=token)
        self.assertEqual(st, 200)

        st, state, _ = self.req("GET", "/api/v3/reach", token=token)
        self.assertEqual(st, 200)
        self.assertFalse(state["push"]["configured"])
        feed_path = state["feed_path"]
        st, ics, ctype = self.req("GET", feed_path)
        self.assertEqual(st, 200)
        self.assertTrue(ctype.startswith("text/calendar"))
        self.assertIn("SUMMARY:底色｜影视鉴赏", ics)  # 订阅按真实时钟出，课表这类周期事项一定在

        # webhook saved, a web profile save does not wipe it
        st, state, _ = self.req("POST", "/api/v3/reach/settings", {"webhook_url": "https://sctapi.ftqq.com/SCTabc.send"}, token=token)
        self.assertEqual(st, 200)
        self.assertEqual(state["push"]["kind"], "serverchan")
        self.assertNotIn("SCTabc", state["push"]["masked_url"][13:-4])
        self.req("POST", "/api/v3/agent/profile", {"major": "智能科学与技术", "push_channel": {"webhook_url": ""}}, token=token)
        st, state, _ = self.req("GET", "/api/v3/reach", token=token)
        self.assertTrue(state["push"]["configured"], "profile save must not clear the webhook")

        # private / non-http webhook refused
        st, err, _ = self.req("POST", "/api/v3/reach/settings", {"webhook_url": "http://127.0.0.1:8080/x"}, token=token)
        self.assertEqual(st, 400)

        # cron: 3-hour reminder pushed once, not twice
        self.sent.clear()
        first = proactive.run_cron_tick(job="reach", now_iso=NOW)
        again = proactive.run_cron_tick(job="reach", now_iso=NOW)
        self.assertEqual(first["pushes_sent"], 1)
        self.assertEqual(again["pushes_sent"], 0)
        self.assertEqual(self.sent[0][1]["title"], "写实验报告 · 还有 2 小时截止"[:32])
        # 07:xx Beijing: today's digest
        self.sent.clear()
        proactive.run_cron_tick(job="reach", now_iso="2026-11-25T07:10:00+08:00")
        self.assertTrue(any("今日安排" in body["title"] for _, body in self.sent))

        # rotating the feed kills the old address
        st, rotated, _ = self.req("POST", "/api/v3/reach/settings", {"rotate_feed": True}, token=token)
        self.assertNotEqual(rotated["feed_path"], feed_path)
        self.assertEqual(self.req("GET", feed_path)[0], 404)
        self.assertEqual(self.req("GET", rotated["feed_path"])[0], 200)
        self.assertEqual(self.req("GET", "/api/v3/calendar/feed/nope.0.abc.ics")[0], 404)


if __name__ == "__main__":
    unittest.main()

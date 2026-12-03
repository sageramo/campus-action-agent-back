"""30+ concurrent user stress verification for competition day readiness."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

from campus_agent import proactive, storage
from campus_agent.auth import register_user
from campus_agent.server import CampusAgentHandler, CampusThreadingHTTPServer


class QuietHandler(CampusAgentHandler):
    def log_message(self, *args):
        pass


class ConcurrencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmpdir = tempfile.TemporaryDirectory()
        storage.reset_db_for_tests(Path(cls.tmpdir.name) / "concurrent.db")
        cls.server = CampusThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        storage.reset_db_for_tests(None)
        cls.tmpdir.cleanup()

    def _call(self, method: str, path: str, payload: dict | None = None, token: str | None = None) -> tuple[int, dict]:
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=15)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read())
        finally:
            conn.close()

    def test_32_users_register_sync_calendar_and_reach_concurrently(self) -> None:
        self.assertGreaterEqual(CampusThreadingHTTPServer.request_queue_size, 64)

        def workflow(idx: int) -> tuple[int, int, int, int]:
            st_h, health = self._call("GET", "/api/health")
            self.assertEqual(st_h, 200)
            self.assertTrue(health["ok"])

            st_r, reg = self._call(
                "POST",
                "/api/v3/auth/register",
                {"email": f"team{idx}@cuc.edu.cn", "password": "Password123!", "display_name": f"同学{idx}"},
            )
            self.assertEqual(st_r, 200)
            token = reg["token"]

            snap = {
                "schema_version": 3,
                "revision": 0,
                "timezone": "Asia/Shanghai",
                "reference_time": "2026-12-03T10:00:00+08:00",
                "sources": [],
                "daily_window": [{"start": "08:00", "end": "22:00"} for _ in range(7)],
                "routines_confirmed": True,
                "routines": [],
                "free_adjustments": [],
                "events": [],
                "tasks": [
                    {
                        "id": f"task-{idx}",
                        "title": f"比赛演示任务-{idx}",
                        "deadline_at": "2026-12-03T23:59:00+08:00",
                        "estimate_minutes": 45,
                        "splittable": True,
                        "min_block_minutes": None,
                        "earliest_start_at": None,
                        "priority": None,
                        "status": "active",
                        "location": None,
                        "materials": [],
                        "source_id": None,
                        "evidence": [],
                        "notes": [],
                    }
                ],
            }
            st_s, synced = self._call(
                "POST",
                "/api/v3/workspace/sync",
                {"base_revision": 0, "snapshot": snap, "xieyi": {}},
                token=token,
            )
            self.assertEqual(st_s, 200)
            self.assertEqual(synced["revision"], 1)

            st_c, cal = self._call(
                "POST",
                "/api/v3/calendar",
                {"snapshot": snap, "now": "2026-12-03T10:00:00+08:00"},
            )
            self.assertEqual(st_c, 200)
            self.assertGreaterEqual(len(cal["layers"]["work"]), 1)

            st_re, reach_data = self._call("GET", "/api/v3/reach", token=token)
            self.assertEqual(st_re, 200)
            self.assertTrue(reach_data["feed_path"].endswith(".ics"))
            return st_h, st_r, st_s, st_c

        with ThreadPoolExecutor(max_workers=32) as pool:
            results = list(pool.map(workflow, range(32)))
        self.assertEqual(len(results), 32)
        self.assertTrue(all(r == (200, 200, 200, 200) for r in results))

    def test_parallel_cron_tick_isolates_one_failing_user_among_30(self) -> None:
        users = [
            register_user({"email": f"cron{i}@cuc.edu.cn", "password": "Password123!"})["user"]
            for i in range(30)
        ]
        bad_id = users[7]["id"]
        orig_reach = proactive.reach_user

        def flaky_reach(u: dict, *, now_iso: str | None = None) -> dict[str, int]:
            if u["id"] == bad_id:
                raise RuntimeError("simulated network error for single user")
            return orig_reach(u, now_iso=now_iso)

        prev = proactive.reach_user
        try:
            proactive.reach_user = flaky_reach
            res = proactive.run_cron_tick(job="reach", now_iso="2026-12-03T10:00:00+08:00")
            self.assertTrue(res["ok"])
            self.assertGreaterEqual(res["users_processed"], 30)
            self.assertEqual(res["errors"], 1)
        finally:
            proactive.reach_user = prev


if __name__ == "__main__":
    unittest.main()

"""Stage 1 observability, desensitized timing logs, and zero-model rules verification tests."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import http.client
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from campus_agent import auth, storage
from campus_agent.server import CampusAgentHandler, CampusThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]


class Stage1ObservabilityAndLatencyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        storage.reset_db_for_tests(Path(self._tmp.name) / "obs.db")
        self.server = CampusThreadingHTTPServer(("127.0.0.1", 0), CampusAgentHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        storage.reset_db_for_tests(None)
        self._tmp.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None, headers: dict[str, str] | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = {"Content-Type": "application/json", **(headers or {})}
        try:
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
            conn.request(method, path, raw_body, hdrs)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw), {k.lower(): v for k, v in resp.getheaders()}
        finally:
            conn.close()

    def test_request_id_version_timing_headers_and_zero_pii_logging(self):
        buf = io.StringIO()
        secret_notice = "绝密个人通知张三学号20269999明天15:00-16:00在图书馆开摄影社例会"
        secret_pw = "SuperSecretPw987654"
        with redirect_stdout(buf):
            st_h, health, hdr_h = self._req("GET", "/api/health")
            self.assertEqual(st_h, 200)
            self.assertEqual(health["version"], "1.32")
            self.assertIn("task_created_at_v1", health["capabilities"])
            self.assertTrue(hdr_h.get("x-request-id", "").startswith("req-"))
            self.assertEqual(hdr_h.get("x-server-version"), "1.32")
            self.assertIn("total;dur=", hdr_h.get("server-timing", ""))

            st_reg, reg, _ = self._req("POST", "/api/v3/auth/register", {"email": "obs@example.edu.cn", "password": secret_pw})
            self.assertEqual(st_reg, 200)
            token = reg["token"]

            with patch("campus_agent.server.extract_notice", side_effect=AssertionError("rules must not call LLM")):
                st_ex, ex, hdr_ex = self._req(
                    "POST",
                    "/api/v3/extract",
                    {"text": secret_notice, "reference_date": "2026-12-12", "mode": "rules"},
                )
                self.assertEqual(st_ex, 200)
                self.assertTrue(hdr_ex.get("x-request-id", "").startswith("req-"))
                self.assertIn("handler;dur=", hdr_ex.get("server-timing", ""))
                self.assertEqual(len(ex["events"]), 1)

            st_err, err_body, hdr_err = self._req(
                "POST",
                "/api/v3/extract",
                {"text": "明天下午三点开摄影社例会", "reference_date": "invalid-date", "mode": "rules"},
                headers={"Authorization": f"Bearer {token}"},
            )
            self.assertEqual(st_err, 400)
            self.assertEqual(err_body["request_id"], hdr_err["x-request-id"])
            self.assertNotIn("reference_date", err_body["error"])

        logs = buf.getvalue()
        self.assertIn("[timing]", logs)
        self.assertNotIn("绝密个人通知", logs)
        self.assertNotIn("20269999", logs)
        self.assertNotIn(secret_pw, logs)
        self.assertNotIn(token, logs)

    def test_rules_notice_diff_burst_concurrency_uses_zero_models(self):
        snap = json.loads((ROOT / "examples/roadshow-photo-club.snapshot.json").read_text(encoding="utf-8"))
        payload = {
            "snapshot": snap,
            "text": "2026年11月26日19:00-20:00举行迎新晚会（中传礼堂）。",
            "reference_date": "2026-11-25",
            "range": {"from": "2026-11-23", "to": "2026-11-29"},
            "mode": "rules",
        }
        with patch("campus_agent.notice_diff.extract_notice", side_effect=AssertionError("rules notice-diff must not call model")):
            with ThreadPoolExecutor(max_workers=10) as pool:
                results = list(pool.map(lambda _: self._req("POST", "/api/v3/notice-diff", payload), range(20)))
        self.assertTrue(all(st == 200 for st, _, _ in results))


if __name__ == "__main__":
    unittest.main()

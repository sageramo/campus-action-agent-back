"""Local cold-start, warm-latency, and tiered concurrency benchmark (NO production or external model calls)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import copy
import http.client
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from campus_agent import auth, storage  # noqa: E402
from campus_agent.layer_import import items_from_rules  # noqa: E402
from campus_agent.server import CampusThreadingHTTPServer, CampusAgentHandler  # noqa: E402


def _pct(vals: list[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * q))))
    return round(s[idx], 2)


def _req(port: int, method: str, path: str, body: dict | None = None, token: str | None = None) -> tuple[float, int, dict | None, dict[str, str]]:
    t0 = time.perf_counter()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    err_type = None
    try:
        conn.request(method, path, raw, headers)
        resp = conn.getresponse()
        resp.read()
        elapsed = (time.perf_counter() - t0) * 1000.0
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return elapsed, resp.status, None, hdrs
    except Exception as exc:
        err_type = type(exc).__name__
        return (time.perf_counter() - t0) * 1000.0, 0, {"error": err_type}, {}
    finally:
        conn.close()


def measure_cold_start(db_path: Path) -> dict[str, float]:
    code = f"""
import time, json
from pathlib import Path
t0 = time.perf_counter()
from campus_agent import server, storage
t_imp = (time.perf_counter() - t0) * 1000
storage.reset_db_for_tests(Path({str(db_path)!r}))
t_db = (time.perf_counter() - t0) * 1000 - t_imp
t1 = time.perf_counter()
server.process_post('/api/v3/extract', {{'text': '明天下午三点到四点在图书馆开摄影社例会。明晚八点前提交摄影作业。', 'reference_date': '2026-12-12', 'mode': 'rules'}})
t_ext = (time.perf_counter() - t1) * 1000
snap = json.loads(Path({str(ROOT / 'examples/roadshow-photo-club.snapshot.json')!r}).read_text())
t2 = time.perf_counter()
server.process_post('/api/v3/calendar', {{'snapshot': snap, 'range': {{'from': '2026-11-23', 'to': '2026-11-29'}}}})
t_cal = (time.perf_counter() - t2) * 1000
t3 = time.perf_counter()
server.process_post('/api/v3/notice-diff', {{'snapshot': snap, 'text': '【通知】摄影社例会改到2026年11月26日19:00-20:00。', 'reference_date': '2026-11-25', 'range': {{'from': '2026-11-23', 'to': '2026-11-29'}}, 'mode': 'rules'}})
t_diff = (time.perf_counter() - t3) * 1000
print(json.dumps({{'import_ms': round(t_imp, 2), 'init_db_ms': round(t_db, 2), 'first_extract_ms': round(t_ext, 2), 'first_calendar_ms': round(t_cal, 2), 'first_notice_diff_ms': round(t_diff, 2)}}))
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    out = subprocess.check_output([sys.executable, "-c", code], env=env, text=True).strip()
    return json.loads(out)


def _large_snapshot(base_snap: dict[str, Any], task_count: int = 80) -> dict[str, Any]:
    snap = copy.deepcopy(base_snap)
    ext = items_from_rules("2026年11月25日14:30-15:30举行摄影社招新说明会。", "2026-11-25")
    snap["sources"].append(ext["source"])
    snap["events"].extend(ext["events"])
    for idx in range(task_count):
        day = 23 + (idx % 7)
        snap["tasks"].append({
            "id": f"bench-t-{idx}",
            "title": f"压测样例任务 {idx}",
            "deadline_at": f"2026-11-{day:02d}T20:00:00+08:00",
            "estimate_minutes": 45,
            "splittable": True,
            "min_block_minutes": 30,
            "earliest_start_at": None,
            "priority": 50,
            "status": "active",
            "location": None,
            "materials": [],
            "source_id": ext["source"]["id"],
            "evidence": [{"field": "title", "origin": "source_text", "source_id": ext["source"]["id"], "quote": "摄影社招新说明会"}],
            "notes": [],
            "created_at": "2026-11-23T09:00:00+08:00",
        })
    return snap


def run_burst(port: int, conc: int, n_requests: int, fn) -> dict[str, Any]:
    with ThreadPoolExecutor(max_workers=conc) as pool:
        results = list(pool.map(lambda i: fn(i), range(n_requests)))
    latencies = [r[0] for r in results]
    ok = sum(1 for r in results if 200 <= r[1] < 300)
    errors = {}
    for r in results:
        if not (200 <= r[1] < 300):
            key = f"http_{r[1]}" if r[1] else (r[2] or {}).get("error", "unknown")
            errors[key] = errors.get(key, 0) + 1
    return {
        "concurrency": conc,
        "requests": n_requests,
        "success": ok,
        "success_rate": round(ok * 100.0 / n_requests, 2),
        "p50_ms": round(statistics.median(latencies), 2),
        "p95_ms": _pct(latencies, 0.95),
        "max_ms": round(max(latencies), 2),
        "errors": errors,
    }


def main() -> None:
    os.environ["SIXU_QUIET_REQUEST_LOG"] = "1"
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        cold = measure_cold_start(td_path / "cold.db")

        storage.reset_db_for_tests(td_path / "bench.db")
        server = CampusThreadingHTTPServer(("127.0.0.1", 0), CampusAgentHandler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()

        try:
            base_snap = json.loads((ROOT / "examples/roadshow-photo-club.snapshot.json").read_text(encoding="utf-8"))
            large_snap = _large_snapshot(base_snap, 80)

            reg = auth.register_user({"email": "bench_stage1@example.edu.cn", "password": "password123"})
            token = reg["token"]
            auth.sync_workspace(reg["user"], {"base_revision": 0, "snapshot": base_snap, "xieyi": {"notes": [], "wishes": [], "goals": []}})

            # Warmup single call
            _req(port, "GET", "/api/health")

            tiers = [(1, 10), (5, 25), (10, 40), (30, 60)]
            suites = {
                "extract_rules": lambda _i: _req(
                    port, "POST", "/api/v3/extract",
                    {"text": "明天下午三点到四点在图书馆开摄影社例会。明晚八点前提交摄影作业。", "reference_date": "2026-12-12", "mode": "rules"},
                ),
                "notice_diff_rules": lambda _i: _req(
                    port, "POST", "/api/v3/notice-diff",
                    {"snapshot": base_snap, "text": "【通知】摄影社例会改到2026年11月26日19:00-20:00。", "reference_date": "2026-11-25", "range": {"from": "2026-11-23", "to": "2026-11-29"}, "mode": "rules"},
                ),
                "calendar_80tasks": lambda _i: _req(
                    port, "POST", "/api/v3/calendar",
                    {"snapshot": large_snap, "range": {"from": "2026-11-23", "to": "2026-11-29"}},
                ),
                "db_workspace_get": lambda _i: _req(port, "GET", "/api/v3/workspace", token=token),
                "db_governance_get": lambda _i: _req(port, "GET", "/api/v3/agent/governance?now=2026-11-29T16:00:00%2B08:00", token=token),
            }
            report = {"cold_start": cold, "tiers": {}}
            for name, fn in suites.items():
                report["tiers"][name] = [run_burst(port, c, n, fn) for c, n in tiers]
            print(json.dumps(report, ensure_ascii=False, indent=2))
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()

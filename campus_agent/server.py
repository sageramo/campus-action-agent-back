from __future__ import annotations

import hmac
import json
import mimetypes
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .academic_progress import AcademicValidationError, MAX_ACADEMIC_BODY_BYTES, evaluate_academic_progress
from .academic_record import get_academic_record, save_academic_record
from .agent_core import decompose_goal, generate_weekly_report, simulate_scenarios
from .auth import (
    AuthError,
    authenticate_header,
    change_password,
    get_me,
    get_workspace,
    load_user_profile_bundle,
    login_user,
    logout_user,
    register_user,
    require_user,
    sync_workspace,
    update_user_profile,
)
from .candidates import validate_extraction_input
from .conflict import detect_conflicts
from .data_loader import DATA_DIR, dataset_summary, load_conflict_cases, load_multitime_samples, parse_sample_documents
from .extractor import parse_notice_text
from .dify_client import ExtractionServiceError, extract_notice, extraction_service_status
from .extraction_access import EXTRACTION_BUDGET, PUBLIC_MODEL_GATE, forwarded_client_ip, local_extraction_allowed
from .snapshot import calculate_snapshot
from .advise import advise
from .agenda_chat import agenda_chat
from .calibration import calibrate_capacity
from .capacity_plan import plan_capacity
from .end_estimate import estimate_end
from .exact_solver import solve_snapshot
from .group_coord import coordinate_group_slots, export_availability_mask
from .image_extract import extract_notice_image
from .layers import calendar_snapshot
from .life_vault import change_vault, sync_life, vault_state
from .layer_import import items_from_candidates, items_from_rules
from .notice_diff import diff_notice
from .observability import RequestTimer
from .papers import paper_pool
from .personal import with_personal
from .proactive import (
    apply_governance_feedback,
    apply_governance_trust,
    create_subscription,
    delete_subscription,
    get_governance_overview,
    list_inbox,
    list_subscriptions,
    resolve_inbox_item,
    run_cron_tick,
    save_weekly_report_to_inbox,
    start_background_scheduler,
)
from .reach_api import feed_for_token, reach_state, subscribe_web_push, test_push, unsubscribe_web_push, update_reach_settings
from .replan import ReplanConflictError, generate_five_minute_starter, parse_state_change, replan_confirm, replan_preview
from .storage import init_db, storage_status
from .timetable import recognize_timetable
from .deepseek_client import deepseek_status
from .planner import plan_snapshot
from .time_utils import DATE_ONLY
from . import __version__


ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = ROOT / "deploy"
MAX_BODY_BYTES = 1_048_576
MAX_SNAPSHOT_BODY_BYTES = 15_000_000


def process_post(path: str, payload: object) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("请求JSON必须是对象")
    timezone = payload.get("timezone", "Asia/Shanghai")
    if path == "/api/v2/calculate":
        return calculate_snapshot(payload)
    if path == "/api/v2/plan":
        return plan_snapshot(payload)
    if path == "/api/v2/extract":
        return extract_notice(payload)
    if path == "/api/v3/calendar":
        return calendar_snapshot(payload)
    if path == "/api/v3/solve":
        return solve_snapshot(payload)
    if path == "/api/v3/notice-diff":
        return diff_notice(payload)
    if path == "/api/v3/calibrate-capacity":
        return calibrate_capacity(payload)
    if path == "/api/v3/group/export-mask":
        return export_availability_mask(payload)
    if path == "/api/v3/group/coordinate":
        return coordinate_group_slots(payload)
    if path == "/api/v3/replan/parse-state":
        return parse_state_change(payload)
    if path == "/api/v3/replan/preview":
        return replan_preview(payload)
    if path == "/api/v3/replan/confirm":
        return replan_confirm(payload)
    if path == "/api/v3/starter":
        return generate_five_minute_starter(payload)
    if path == "/api/v3/capacity/plan":
        return plan_capacity(payload)
    if path == "/api/v3/timetable":
        return recognize_timetable(payload)
    if path == "/api/v3/estimate-end":
        return estimate_end(payload)
    if path == "/api/v3/chat":
        return agenda_chat(payload)
    if path == "/api/v3/advise":
        return advise(payload)
    if path == "/api/v3/extract":
        mode = payload.get("mode", "rules")
        if mode == "image":
            return extract_notice_image(payload)
        request = {key: value for key, value in payload.items() if key != "mode"}
        text, reference_date, _ = validate_extraction_input(request)
        if mode == "rules":
            return with_personal(text, reference_date, lambda rest: items_from_rules(rest, reference_date))
        if mode == "model":
            return with_personal(text, reference_date,
                                 lambda rest: items_from_candidates(extract_notice({**request, "text": rest}), rest, reference_date))
        raise ValueError("mode 只能是 rules、model 或 image")
    if path == "/api/parse":
        return parse_notice_text(payload.get("text"), source="user input", reference_date=payload.get("reference_date"), timezone=timezone).to_dict()
    if path == "/api/conflicts":
        if "now" in payload and payload["now"] is None:
            raise ValueError("now不能显式传null；请提供参照时刻，或省略以使用服务器当前时间")
        if "availability" in payload and payload["availability"] is None:
            raise ValueError("availability不能显式传null；空数组表示没有空闲，省略表示未知")
        return detect_conflicts(payload.get("tasks", []), now=payload.get("now"), availability=payload.get("availability"), timezone=timezone)
    raise ValueError("unknown endpoint")


def write_cors(handler: BaseHTTPRequestHandler) -> None:
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
    handler.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Sixu-Access, X-Sixu-Cron-Secret")
    handler.send_header("Access-Control-Expose-Headers", "X-Request-Id, X-Server-Version, Server-Timing")
    handler.send_header("Access-Control-Max-Age", "86400")


def json_response(handler: BaseHTTPRequestHandler, data: object, status: int = 200, *, timer: RequestTimer | None = None) -> None:
    body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    try:
        handler.send_response(status)
        write_cors(handler)
        if timer is not None:
            handler.send_header("X-Request-Id", timer.req_id)
            handler.send_header("X-Server-Version", __version__)
            handler.send_header("Server-Timing", timer.server_timing_header())
        else:
            handler.send_header("X-Server-Version", __version__)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError):
        pass


class CampusAgentHandler(BaseHTTPRequestHandler):
    server_version = f"Sixu/{__version__}"

    def log_message(self, fmt: str, *args: object) -> None:
        print("[server]", self.address_string(), "-", fmt % args)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        write_cors(self)
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        timer = RequestTimer(method="GET", path=path, version=__version__)
        if path in {"/", ""}:
            return json_response(
                self,
                {
                    "ok": True,
                    "name": "司序·知所先后 API",
                    "message": "Backend is running. /api/v2/extract is a separately configured local model service.",
                    "endpoints": ["/api/health", "/api/summary", "/api/multitime", "/api/conflict-cases", "/api/parse", "/api/conflicts", "/api/v2/calculate", "/api/v2/extract", "/api/v2/plan", "/api/v3/calendar", "/api/v3/extract", "/api/v3/timetable", "/api/v3/estimate-end", "/api/v3/advise", "/api/v3/chat", "/api/v3/solve", "/api/v3/notice-diff", "/api/v3/calibrate-capacity", "/api/v3/group/export-mask", "/api/v3/group/coordinate", "/api/v3/replan/parse-state", "/api/v3/replan/preview", "/api/v3/replan/confirm", "/api/v3/starter", "/api/v3/capacity/plan", "/api/v3/academic/progress", "/api/v3/life/vault", "/api/v3/life/sync", "/api/v3/papers"],
                },
                timer=timer,
            )
        if path == "/api/health":
            return json_response(self, {"ok": True, "name": "司序·知所先后 API", "version": __version__, "capabilities": ["notice_candidates", "snapshot_v2", "model_notice_candidates_v1", "partial_fixed_start_v1", "bounded_planning_v1", "source_condition_guards_v1", "reminder_consolidation_v1", "date_reminder_folding_v1", "pending_event_supplement_v1", "attendance_requirement_folding_v1", "time_layers_v3", "timetable_v3", "timetable_image_v3", "appointments_v3", "conflict_strategies_v1", "end_estimate_v1", "public_model_access_v1", "strategy_advice_v1", "personal_reminders_v1", "agenda_chat_v1", "agenda_time_validation_v1", "exact_solver_v1", "notice_diff_v1", "capacity_calibration_v1", "privacy_group_coord_v1", "separate_clock_now_v1", "focus_cognitive_scheduling_v1", "replan_loop_v1", "starter_material_v1", "capacity_plan_v1", "agenda_chat_tools_v1", "agenda_chat_proposals_v1", "agenda_chat_steward_v1", "notice_image_v1", "auth_accounts_v1", "cloud_sync_v1", "agent_memory_v1", "goal_decompose_v1", "scenario_simulate_v1", "proactive_sensing_v1", "cron_scheduler_v1", "weekly_report_v1", "calendar_feed_v1", "push_reach_v1", "quiet_path_v1", "legible_filter_audit_v1", "graduated_trust_v1", "dropped_threads_v1", "password_change_v1", "web_push_v1", "task_created_at_v1", "weekly_threads_v2", "multi_clause_personal_v1", "request_timing_v1", "academic_progress_v1", "academic_sync_v1", "life_vault_v1", "paper_pool_v1"], "model_extraction": extraction_service_status(), "timetable_model": deepseek_status(), "model_access": PUBLIC_MODEL_GATE.status(), "storage": storage_status()}, timer=timer)
        if path.startswith("/api/v3/calendar/feed/") and path.endswith(".ics"):
            # 系统日历订阅：日历 App 带不了 Authorization 头，所以口令在地址里（HMAC 签名，可在设置里作废换新）。
            text = feed_for_token(path[len("/api/v3/calendar/feed/"):-len(".ics")])
            if text is None:
                return json_response(self, {"error": "订阅地址无效或已作废"}, 404)
            body = text.encode("utf-8")
            self.send_response(200)
            write_cors(self)
            self.send_header("Content-Type", "text/calendar; charset=utf-8")
            self.send_header("Content-Disposition", 'inline; filename="sixu.ics"')
            self.send_header("Cache-Control", "no-cache, max-age=0")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return None
        if path == "/api/v3/papers":
            # 公开、只读、分类有白名单且带缓存：访客也能用，外呼次数与访问量无关。
            try:
                return json_response(self, paper_pool(query.get("cats", [""])[0]), timer=timer)
            except ValueError as exc:
                return json_response(self, {"error": str(exc), "code": "validation_error"}, 400, timer=timer)
        if path == "/api/v3/reach":
            try:
                return json_response(self, reach_state(require_user(self.headers.get("Authorization"))))
            except AuthError as exc:
                return json_response(self, {"error": str(exc), "code": exc.code, **exc.details}, exc.status)
        if path in {"/api/v3/auth/me", "/api/v3/workspace", "/api/v3/agent/profile", "/api/v3/agent/subscriptions", "/api/v3/agent/inbox", "/api/v3/agent/governance", "/api/v3/life/vault", "/api/v3/academic/record"}:
            try:
                t_handler = time.perf_counter()
                user = require_user(self.headers.get("Authorization"))
                if path == "/api/v3/auth/me":
                    res = get_me(user)
                elif path == "/api/v3/workspace":
                    res = get_workspace(user)
                elif path == "/api/v3/agent/profile":
                    prof, fb, updated_at = load_user_profile_bundle(user["id"])
                    res = {"profile": prof, "feedback": fb, "updated_at": updated_at}
                elif path == "/api/v3/agent/subscriptions":
                    res = {"subscriptions": list_subscriptions(user)}
                elif path == "/api/v3/agent/governance":
                    res = get_governance_overview(user, now_iso=query.get("now", [None])[0])
                elif path == "/api/v3/life/vault":
                    res = vault_state(user)
                elif path == "/api/v3/academic/record":
                    res = get_academic_record(user)
                else:
                    res = {"items": list_inbox(user)}
                timer.mark("handler", t_handler)
                timer.emit_log(status=200)
                return json_response(self, res, timer=timer)
            except AuthError as exc:
                timer.emit_log(status=exc.status, error_code=exc.code)
                return json_response(self, {"error": str(exc), "code": exc.code, "request_id": timer.req_id, **exc.details}, exc.status, timer=timer)
        if path == "/api/summary":
            return json_response(self, dataset_summary(DATA_DIR))
        if path == "/api/multitime":
            return json_response(self, load_multitime_samples(DATA_DIR))
        if path == "/api/conflict-cases":
            return json_response(self, load_conflict_cases(DATA_DIR))
        if path == "/api/analyze-case":
            case_id = query.get("id", [""])[0]
            cases = load_conflict_cases(DATA_DIR).get("cases", [])
            case = next((item for item in cases if item.get("case_id") == case_id), None) if case_id else (cases[0] if cases else None)
            if not case:
                return json_response(self, {"error": "no case found"}, 404)
            reference = case.get("scenario_period", {}).get("start")
            assumptions = []
            if isinstance(reference, str) and DATE_ONLY.fullmatch(reference):
                reference += " 00:00"
                assumptions.append("历史演示案例只给起始日期，本接口显式以当日00:00重放；这不是用户当前时刻。")
            try:
                analysis = detect_conflicts(case.get("tasks", []), now=reference)
            except ValueError as exc:
                return json_response(self, {"error": str(exc)}, 400)
            analysis["warnings"].extend(assumptions)
            return json_response(self, {"case": case, "analysis": analysis})
        if path == "/api/parsed-samples":
            try:
                limit = int(query.get("limit", ["10"])[0])
                if not 0 <= limit <= 100:
                    raise ValueError
            except ValueError:
                return json_response(self, {"error": "limit must be an integer from 0 to 100"}, 400)
            return json_response(self, parse_sample_documents(DATA_DIR, limit=limit))
        return self.serve_static(path)

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        prefix = "/api/v3/agent/subscriptions/"
        if not parsed.path.startswith(prefix) or len(parsed.path) <= len(prefix):
            return json_response(self, {"error": "unknown endpoint"}, 404)
        sub_id = parsed.path[len(prefix):].strip("/")
        try:
            user = require_user(self.headers.get("Authorization"))
            return json_response(self, delete_subscription(user, sub_id))
        except AuthError as exc:
            return json_response(self, {"error": str(exc), "code": exc.code, **exc.details}, exc.status)
        except ValueError as exc:
            return json_response(self, {"error": str(exc)}, 404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        timer = RequestTimer(method="POST", path=parsed.path, version=__version__)
        resolve_item_id: str | None = None
        if parsed.path.startswith("/api/v3/agent/inbox/") and parsed.path.endswith("/resolve"):
            inner = parsed.path[len("/api/v3/agent/inbox/"):-len("/resolve")].strip("/")
            if inner and "/" not in inner:
                resolve_item_id = inner
        core_routes = {"/api/parse", "/api/conflicts", "/api/v2/calculate", "/api/v2/extract", "/api/v2/plan", "/api/v3/calendar", "/api/v3/extract", "/api/v3/timetable", "/api/v3/estimate-end", "/api/v3/advise", "/api/v3/chat", "/api/v3/solve", "/api/v3/notice-diff", "/api/v3/calibrate-capacity", "/api/v3/group/export-mask", "/api/v3/group/coordinate", "/api/v3/replan/parse-state", "/api/v3/replan/preview", "/api/v3/replan/confirm", "/api/v3/starter", "/api/v3/capacity/plan"}
        cloud_routes = {"/api/v3/academic/record", "/api/v3/life/vault", "/api/v3/life/sync", "/api/v3/reach/settings", "/api/v3/reach/test", "/api/v3/reach/web-push/subscribe", "/api/v3/reach/web-push/unsubscribe", "/api/v3/auth/register", "/api/v3/auth/login", "/api/v3/auth/logout", "/api/v3/auth/change-password", "/api/v3/workspace/sync", "/api/v3/academic/progress", "/api/v3/agent/profile", "/api/v3/agent/decompose-goal", "/api/v3/agent/simulate", "/api/v3/agent/weekly-report", "/api/v3/agent/subscriptions", "/api/v3/agent/run-now", "/api/v3/cron/tick", "/api/v3/agent/governance/feedback", "/api/v3/agent/governance/trust"}
        if parsed.path not in core_routes and parsed.path not in cloud_routes and resolve_item_id is None:
            timer.emit_log(status=404, error_code="unknown_endpoint")
            return json_response(self, {"error": "unknown endpoint", "code": "unknown_endpoint", "request_id": timer.req_id}, 404, timer=timer)
        budget_acquired = False
        req_mode: str | None = None
        try:
            t_read = time.perf_counter()
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0:
                raise ValueError("Content-Length不得为负数")
            snapshot_request = parsed.path in {"/api/v2/calculate", "/api/v2/plan", "/api/v3/calendar", "/api/v3/solve", "/api/v3/notice-diff", "/api/v3/calibrate-capacity", "/api/v3/group/export-mask", "/api/v3/replan/parse-state", "/api/v3/replan/preview", "/api/v3/replan/confirm", "/api/v3/capacity/plan", "/api/v3/chat", "/api/v3/workspace/sync", "/api/v3/agent/decompose-goal", "/api/v3/agent/simulate", "/api/v3/agent/weekly-report"}
            life_request = parsed.path == "/api/v3/life/sync"  # 500 条密文，每条至多 8KiB
            # Timetable and notice/poster screenshots arrive as base64 and can exceed 1MiB.
            if parsed.path == "/api/v3/academic/progress":
                limit = MAX_ACADEMIC_BODY_BYTES
            else:
                limit = MAX_SNAPSHOT_BODY_BYTES if snapshot_request or life_request or parsed.path in {"/api/v3/timetable", "/api/v3/extract"} else MAX_BODY_BYTES
            if length > limit:
                if parsed.path == "/api/v3/academic/progress":
                    message = "请求体超过256KiB，请精简学业记录后重试"
                else:
                    message = "快照超过15,000,000字节，请导出并拆分清单后重试" if snapshot_request else "请求体过大，请缩小图片或分批处理" if parsed.path in {"/api/v3/timetable", "/api/v3/extract"} else "请求体超过1MiB，请分批处理"
                timer.mark("read", t_read)
                timer.emit_log(status=413, error_code="payload_too_large")
                return json_response(self, {"error": message, "code": "payload_too_large", "request_id": timer.req_id}, 413, timer=timer)
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            def reject_constant(value: str) -> None:
                raise ValueError(f"JSON不允许{value}")
            payload = json.loads(raw, parse_constant=reject_constant)
            timer.mark("parse", t_read)
            if isinstance(payload, dict) and isinstance(payload.get("mode"), str):
                req_mode = payload.get("mode")
            model_request = (
                parsed.path == "/api/v2/extract"
                or (
                    parsed.path in {"/api/v3/extract", "/api/v3/notice-diff", "/api/v3/timetable", "/api/v3/estimate-end", "/api/v3/advise", "/api/v3/chat", "/api/v3/replan/parse-state", "/api/v3/starter", "/api/v3/agent/decompose-goal"}
                    and isinstance(payload, dict)
                    and payload.get("mode", "model" if parsed.path == "/api/v3/timetable" else "rules") in {"model", "image"}
                )
                or (
                    parsed.path == "/api/v3/replan/preview"
                    and isinstance(payload, dict)
                    and bool(payload.get("include_starter"))
                    and payload.get("starter_mode", "rules") == "model"
                )
            )
            # The local workbench is trusted; anything else needs the server's access code and stays
            # within the daily caps (extraction_access.PublicModelGate).
            public_client = None
            if model_request and not local_extraction_allowed(self.client_address[0], self.headers.get("Origin")):
                client = forwarded_client_ip(self.client_address[0], self.headers.get("X-Forwarded-For"))
                auth_user = authenticate_header(self.headers.get("Authorization"))
                actor_key = f"user:{auth_user['id']}" if auth_user else client
                refused = PUBLIC_MODEL_GATE.check(client, self.headers.get("Origin"), self.headers.get("X-Sixu-Access"), actor_key=actor_key)
                if refused:
                    message, status, code = refused
                    return json_response(self, {"error": message, "code": code}, status)
                public_client = actor_key
            if model_request:
                budget_error = EXTRACTION_BUDGET.acquire()
                if budget_error:
                    if public_client is not None:
                        PUBLIC_MODEL_GATE.refund(public_client)
                    return json_response(self, {"error": budget_error, "code": "model_request_limit"}, 429)
                budget_acquired = True
            t_handler = time.perf_counter()
            auth_header = self.headers.get("Authorization")
            if parsed.path == "/api/v3/auth/register":
                result = register_user(payload)
            elif parsed.path == "/api/v3/auth/login":
                result = login_user(payload)
            elif parsed.path == "/api/v3/auth/logout":
                result = logout_user(auth_header)
            elif parsed.path == "/api/v3/auth/change-password":
                result = change_password(auth_header, payload)
            elif parsed.path == "/api/v3/workspace/sync":
                result = sync_workspace(require_user(auth_header), payload)
            elif parsed.path == "/api/v3/life/vault":
                result = change_vault(require_user(auth_header), payload)
            elif parsed.path == "/api/v3/life/sync":
                result = sync_life(require_user(auth_header), payload)
            elif parsed.path == "/api/v3/academic/record":
                result = save_academic_record(require_user(auth_header), payload)
            elif parsed.path == "/api/v3/academic/progress":
                require_user(auth_header)
                result = evaluate_academic_progress(payload)
            elif parsed.path == "/api/v3/agent/profile":
                result = update_user_profile(require_user(auth_header), payload)
            elif parsed.path == "/api/v3/agent/governance/feedback":
                result = apply_governance_feedback(require_user(auth_header), payload)
            elif parsed.path == "/api/v3/agent/governance/trust":
                result = apply_governance_trust(require_user(auth_header), payload)
            elif parsed.path == "/api/v3/reach/settings":
                result = update_reach_settings(require_user(auth_header), payload)
            elif parsed.path == "/api/v3/reach/test":
                result = test_push(require_user(auth_header), payload)
            elif parsed.path == "/api/v3/reach/web-push/subscribe":
                result = subscribe_web_push(require_user(auth_header), payload)
            elif parsed.path == "/api/v3/reach/web-push/unsubscribe":
                result = unsubscribe_web_push(require_user(auth_header), payload)
            elif parsed.path == "/api/v3/agent/subscriptions":
                result = create_subscription(require_user(auth_header), payload)
            elif resolve_item_id is not None:
                if not isinstance(payload, dict):
                    raise ValueError("请求JSON必须是对象")
                result = resolve_inbox_item(require_user(auth_header), resolve_item_id, payload.get("action"))
            elif parsed.path == "/api/v3/agent/run-now":
                user = require_user(auth_header)
                job = str(payload.get("job") or "all") if isinstance(payload, dict) else "all"
                result = run_cron_tick(job=job, user=user)
            elif parsed.path == "/api/v3/cron/tick":
                cron_secret = os.environ.get("SIXU_CRON_SECRET", "").strip()
                given = (self.headers.get("X-Sixu-Cron-Secret") or "").strip()
                if cron_secret:
                    if not given or not hmac.compare_digest(given, cron_secret):
                        raise AuthError("定时任务密钥无效。", 403, "forbidden")
                elif not local_extraction_allowed(self.client_address[0], None):
                    raise AuthError("服务端未配置 SIXU_CRON_SECRET，只允许本机触发。", 403, "forbidden")
                job = str(payload.get("job") or "all") if isinstance(payload, dict) else "all"
                result = run_cron_tick(job=job)
            elif parsed.path == "/api/v3/agent/decompose-goal":
                user = authenticate_header(auth_header)
                prof = load_user_profile_bundle(user["id"])[0] if user else None
                result = decompose_goal(payload, profile=prof)
            elif parsed.path == "/api/v3/agent/simulate":
                result = simulate_scenarios(payload)
            elif parsed.path == "/api/v3/agent/weekly-report":
                user = authenticate_header(auth_header)
                if user and isinstance(payload, dict) and payload.get("save_to_inbox"):
                    result = save_weekly_report_to_inbox(user, now_iso=payload.get("now"))
                else:
                    prof = load_user_profile_bundle(user["id"])[0] if user else None
                    result = generate_weekly_report(payload, profile=prof)
            elif parsed.path == "/api/v3/chat":
                chat_payload = payload
                if isinstance(payload, dict) and "profile" not in payload:
                    user = authenticate_header(auth_header)
                    if user:
                        chat_payload = {**payload, "profile": load_user_profile_bundle(user["id"])[0]}
                result = process_post(parsed.path, chat_payload)
            else:
                result = process_post(parsed.path, payload)
            timer.mark("handler", t_handler)
        except AuthError as exc:
            timer.emit_log(status=exc.status, mode=req_mode, error_code=exc.code)
            return json_response(self, {"error": str(exc), "code": exc.code, "request_id": timer.req_id, **exc.details}, exc.status, timer=timer)
        except ReplanConflictError as exc:
            timer.emit_log(status=exc.status, mode=req_mode, error_code=exc.code)
            return json_response(self, {"error": str(exc), "code": exc.code, "request_id": timer.req_id, **exc.details}, exc.status, timer=timer)
        except ExtractionServiceError as exc:
            timer.emit_log(status=exc.status, mode=req_mode, error_code=exc.code)
            return json_response(self, {"error": str(exc), "code": exc.code, "request_id": timer.req_id}, exc.status, timer=timer)
        except AcademicValidationError as exc:
            timer.emit_log(status=exc.status, mode=req_mode, error_code=exc.code)
            return json_response(self, {"error": str(exc), "code": exc.code, "request_id": timer.req_id}, exc.status, timer=timer)
        except (ValueError, UnicodeError, RecursionError) as exc:
            timer.emit_log(status=400, mode=req_mode, error_code="validation_error")
            return json_response(self, {"error": str(exc).replace("reference_date", "原通知参照日"), "code": "validation_error", "request_id": timer.req_id}, 400, timer=timer)
        finally:
            if budget_acquired:
                EXTRACTION_BUDGET.release()
        timer.emit_log(status=200, mode=req_mode)
        return json_response(self, result, timer=timer)

    def serve_static(self, path: str) -> None:
        file_path = (WEB_DIR / path.lstrip("/")).resolve()
        if WEB_DIR.resolve() not in file_path.parents and file_path != WEB_DIR.resolve():
            return json_response(self, {"error": "forbidden"}, 403)
        if not file_path.exists() or not file_path.is_file():
            return json_response(self, {"error": "not found"}, 404)
        content_type = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
        body = file_path.read_bytes()
        self.send_response(200)
        write_cors(self)
        if content_type.startswith("text/") or content_type in {"application/javascript", "application/json"}:
            self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        else:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class CampusThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64


def run(host: str | None = None, port: int | None = None) -> None:
    init_db()
    start_background_scheduler()
    host = host or os.environ.get("HOST", "127.0.0.1")
    port = port or int(os.environ.get("PORT", "8765"))
    server = CampusThreadingHTTPServer((host, port), CampusAgentHandler)
    print(f"Campus Agent API running at http://{host}:{port}")
    server.serve_forever()


if __name__ == "__main__":
    run()

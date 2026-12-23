"""Core personal-management Agent capabilities (01/02/06/07/08) on top of v3 deterministic scheduling.

Everything quantitative (capacity verdicts, scenario deltas, 28d focus metrics, goal alignment)
stays 100% deterministic; optional model mode only drafts milestone phrasing inside strict schemas.
"""
from __future__ import annotations

from calendar import monthrange
from copy import deepcopy
from datetime import date, datetime, timedelta
import hashlib
import json
import re
from typing import Any

from .capacity_plan import check_scope_capacity, _week_monday
from .deepseek_client import chat_json, deepseek_status
from .governance import default_governance, normalize_governance
from .layers import _minutes, calendar_snapshot, validate_snapshot_v3
from .snapshot import _instant
from .time_utils import get_zone

SLOT_WINDOWS = {
    "chen": {"name": "晨 · 上午", "start": "06:00:00", "end": "12:00:00"},
    "wu": {"name": "午 · 中午", "start": "12:00:00", "end": "13:30:00"},
    "bu": {"name": "晡 · 下午", "start": "13:30:00", "end": "18:00:00"},
    "mu": {"name": "暮 · 晚间", "start": "18:00:00", "end": "24:00:00"},
}
VALID_SLOTS = tuple(SLOT_WINDOWS.keys())


def _clean_str(val: object, max_len: int = 120) -> str:
    return str(val or "").strip()[:max_len]


def _clean_str_list(val: object, max_items: int = 12, max_len: int = 80) -> list[str]:
    if not isinstance(val, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in val:
        s = _clean_str(item, max_len)
        if s and s not in seen:
            seen.add(s)
            out.append(s)
        if len(out) >= max_items:
            break
    return out


def default_profile() -> dict[str, Any]:
    return {
        "major": "",
        "grade": "",
        "stage": "",
        "primary_goals": [],
        "interests": [],
        "constraints": "",
        "preferred_focus_slots": [],
        "rhythm_customized": False,
        "memory_facts": [],
        "push_channel": {"webhook_url": "", "email_enabled": False, "digest": True, "soon": True, "feed_version": 0, "lead_minutes": 30, "web_push_subscriptions": []},
        "governance": default_governance(),
    }


def normalize_profile(raw: object) -> dict[str, Any]:
    base = default_profile()
    if not isinstance(raw, dict):
        return base
    base["major"] = _clean_str(raw.get("major"), 60)
    base["grade"] = _clean_str(raw.get("grade"), 40)
    base["stage"] = _clean_str(raw.get("stage"), 60)
    base["primary_goals"] = _clean_str_list(raw.get("primary_goals"), 8, 80)
    base["interests"] = _clean_str_list(raw.get("interests"), 12, 40)
    base["constraints"] = _clean_str(raw.get("constraints"), 240)
    base["rhythm_customized"] = bool(raw.get("rhythm_customized", False))
    slots = raw.get("preferred_focus_slots")
    if isinstance(slots, list):
        valid = [str(s) for s in slots if str(s) in VALID_SLOTS]
        base["preferred_focus_slots"] = list(dict.fromkeys(valid))
    facts_raw = raw.get("memory_facts")
    if isinstance(facts_raw, list):
        facts = []
        for item in facts_raw[:40]:
            if isinstance(item, str):
                text = _clean_str(item, 140)
                if text:
                    facts.append({"id": f"mf-{hashlib.sha256(text.encode('utf-8')).hexdigest()[:8]}", "text": text, "category": "habit", "confirmed": True, "created_at": ""})
            elif isinstance(item, dict):
                text = _clean_str(item.get("text"), 140)
                if text:
                    facts.append({
                        "id": _clean_str(item.get("id"), 40) or f"mf-{hashlib.sha256(text.encode('utf-8')).hexdigest()[:8]}",
                        "text": text,
                        "category": _clean_str(item.get("category") or "habit", 24),
                        "confirmed": bool(item.get("confirmed", True)),
                        "created_at": _clean_str(item.get("created_at"), 40),
                    })
        base["memory_facts"] = facts
    push = raw.get("push_channel")
    if isinstance(push, dict):
        try:
            feed_version = max(0, min(10_000, int(push.get("feed_version") or 0)))
        except (TypeError, ValueError):
            feed_version = 0
        try:
            lead = int(push.get("lead_minutes") or 30)
        except (TypeError, ValueError):
            lead = 30
        web_subs_raw = push.get("web_push_subscriptions")
        web_subs: list[dict[str, Any]] = []
        if isinstance(web_subs_raw, list):
            for entry in web_subs_raw[-5:]:
                if not isinstance(entry, dict):
                    continue
                ep = _clean_str(entry.get("endpoint"), 1000)
                keys = entry.get("keys") if isinstance(entry.get("keys"), dict) else {}
                p256dh = _clean_str(keys.get("p256dh"), 200)
                auth = _clean_str(keys.get("auth"), 100)
                if ep and p256dh and auth:
                    web_subs.append({
                        "endpoint": ep,
                        "keys": {"p256dh": p256dh, "auth": auth},
                        "label": _clean_str(entry.get("label") or "本机设备", 60),
                        "updated_at": _clean_str(entry.get("updated_at"), 40),
                    })
        base["push_channel"] = {
            "webhook_url": _clean_str(push.get("webhook_url"), 300),
            "email_enabled": bool(push.get("email_enabled", False)),
            "digest": push.get("digest", True) is not False,
            "soon": push.get("soon", True) is not False,
            "feed_version": feed_version,
            "lead_minutes": lead if lead in (10, 15, 30, 60, 120) else 30,
            "web_push_subscriptions": web_subs,
        }
    if "governance" in raw:
        base["governance"] = normalize_governance(raw.get("governance"))
    return base


def _char_bigrams(text: str) -> set[str]:
    clean = re.sub(r"[\s，。、；：！？,.!?()（）「」【】\-]+", "", text.lower())
    if len(clean) < 2:
        return {clean} if clean else set()
    return {clean[i : i + 2] for i in range(len(clean) - 1)}


def _title_matches_goal(text: str, goal_tokens: list[tuple[str, set[str]]]) -> bool:
    low = text.lower()
    grams = _char_bigrams(text)
    for g_text, g_grams in goal_tokens:
        if len(g_text) >= 2 and g_text in low:
            return True
        if grams and g_grams and len(grams & g_grams) >= 2:
            return True
    return False


def recompute_feedback_metrics(
    snapshot: dict[str, Any] | None,
    xieyi: dict[str, Any] | None,
    calibration: list[dict[str, Any]] | None,
    now_iso: str | None = None,
    *,
    profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute 7d/28d execution feedback, optimism inflation, goal alignment, and adaptive hints (07 + honest 05)."""
    zone = get_zone()
    now_dt = _instant(now_iso, "now").astimezone(zone) if now_iso else datetime.now(zone)
    today = now_dt.date()
    day_7 = today - timedelta(days=6)
    day_28 = today - timedelta(days=27)

    x_data = xieyi if isinstance(xieyi, dict) else {}
    logs = x_data.get("logs") if isinstance(x_data.get("logs"), list) else []
    goals = x_data.get("goals") if isinstance(x_data.get("goals"), list) else []

    study_7d = leisure_7d = study_28d = leisure_28d = 0
    active_days: set[str] = set()
    goal_phrases: list[tuple[str, set[str]]] = []
    for g in goals:
        if isinstance(g, dict) and isinstance(g.get("title"), str) and g["title"].strip():
            t = g["title"].strip().lower()
            goal_phrases.append((t, _char_bigrams(t)))
    if isinstance(profile, dict):
        for g_str in profile.get("primary_goals") or []:
            t = str(g_str).strip().lower()
            if t:
                goal_phrases.append((t, _char_bigrams(t)))

    tasks = (snapshot.get("tasks") or []) if isinstance(snapshot, dict) else []
    task_map = {t.get("id"): t for t in tasks if isinstance(t, dict) and t.get("id")}
    aligned_study_28d = 0

    for log in logs:
        if not isinstance(log, dict):
            continue
        kind = log.get("kind")
        if kind not in {"study", "leisure"}:
            continue
        try:
            d = date.fromisoformat(str(log.get("date") or ""))
            mins = max(0, int(log.get("minutes") or 0))
        except (ValueError, TypeError):
            continue
        if mins <= 0:
            continue
        if day_28 <= d <= today:
            active_days.add(d.isoformat())
            if kind == "study":
                study_28d += mins
                linked = task_map.get(log.get("taskId"))
                combined = f"{log.get('title') or ''} {linked.get('title') if linked else ''}".strip()
                if goal_phrases and _title_matches_goal(combined, goal_phrases):
                    aligned_study_28d += mins
            else:
                leisure_28d += mins
        if day_7 <= d <= today:
            if kind == "study":
                study_7d += mins
            else:
                leisure_7d += mins

    completed = active = overdue = 0
    for t in tasks:
        if not isinstance(t, dict):
            continue
        st = t.get("status")
        if st == "completed":
            completed += 1
        elif st == "active":
            active += 1
            dl = t.get("deadline_at")
            if isinstance(dl, str) and dl:
                try:
                    if _instant(dl, "deadline_at") < now_dt:
                        overdue += 1
                except ValueError:
                    pass
    total_non_cancelled = completed + active
    completion_rate = round(completed / total_non_cancelled, 3) if total_non_cancelled else 1.0

    ratios: list[float] = []
    for entry in (calibration or [])[-20:]:
        if not isinstance(entry, dict):
            continue
        try:
            est = float(entry.get("estimated_minutes") or 0)
            act = float(entry.get("actual_minutes") or 0)
        except (ValueError, TypeError):
            continue
        if est >= 5 and act >= 1:
            ratios.append(min(3.0, max(0.3, act / est)))
    optimism_factor = round(sum(ratios) / len(ratios), 2) if ratios else 1.0

    total_28d = study_28d + leisure_28d
    study_ratio = round(study_28d / total_28d, 3) if total_28d else 0.0
    goal_alignment_pct = round((aligned_study_28d / study_28d) * 100) if (study_28d and goal_phrases) else (100 if not study_28d else 0)

    recommendations: list[dict[str, str]] = []
    if optimism_factor >= 1.2:
        recommendations.append({
            "code": "optimism_bias",
            "level": "warn",
            "title": f"任务耗时低估偏置 ×{optimism_factor}",
            "detail": f"最近记录显示实际耗时平均是预估的 {optimism_factor} 倍，后续排期与拆解建议自动乘以 {optimism_factor} 留缓冲。",
            "action_hint": "给下周新增任务多留 25% 弹性余量",
        })
    if overdue > 0:
        recommendations.append({
            "code": "overdue_tasks",
            "level": "warn",
            "title": f"当前有 {overdue} 项已过截止待清零",
            "detail": "存在未消化的逾期任务，建议在「研墨」使用重排或在「诸事」调整截止日期，避免继续挤压本周留白。",
            "action_hint": "先清理逾期项再接新承诺",
        })
    if study_28d >= 60 and goal_phrases and goal_alignment_pct < 40:
        recommendations.append({
            "code": "low_goal_alignment",
            "level": "info",
            "title": f"28 天专注只有 {goal_alignment_pct}% 对齐你的「青云」",
            "detail": "近期大量砚耕时间落在了临时杂务或非目标事项上，建议下周优先在「晨/晡」锁定一块完整时段给核心志向。",
            "action_hint": "使用「志向拆解」落入本周具体时段",
        })
    if not recommendations:
        recommendations.append({
            "code": "healthy_loop",
            "level": "ok",
            "title": "节奏稳定，估算与执行基本同步",
            "detail": "近四周任务完成率与专注节律保持平稳，可以按现有节奏继续推进青云。",
            "action_hint": "每周日生成一次复盘周报即可",
        })

    return {
        "computed_at": now_dt.replace(microsecond=0).isoformat(),
        "study_7d_minutes": study_7d,
        "leisure_7d_minutes": leisure_7d,
        "study_28d_minutes": study_28d,
        "leisure_28d_minutes": leisure_28d,
        "active_days_28d": len(active_days),
        "study_leisure_ratio": study_ratio,
        "completed_tasks": completed,
        "active_tasks": active,
        "overdue_tasks": overdue,
        "completion_rate": completion_rate,
        "optimism_factor": optimism_factor,
        "goal_alignment_pct": goal_alignment_pct,
        "adaptive_recommendations": recommendations,
    }


def _extract_available_weekly_minutes(snapshot: dict[str, Any] | None, now_iso: str | None) -> int | None:
    if not isinstance(snapshot, dict) or not snapshot.get("daily_window"):
        return None
    validate_snapshot_v3(snapshot)
    now_ref = now_iso or snapshot.get("reference_time")
    cap = check_scope_capacity({"snapshot": snapshot, "now": now_ref, "scope": "week"})
    return int(cap.get("available_minutes") or 0)


# 没有模型时按志向的样子拆四步；和前端 sice-agent.js 的 STEP_WORDS 一致
STEP_WORDS = (
    (re.compile(r"考|复习|六级|四级|期末|期中|雅思|托福|刷题"), ("做一套摸摸底，找出弱的几块", "把弱的几块补一遍", "掐着时间再做一套", "只看错题，收个尾")),
    (re.compile(r"论文|报告|综述|初稿|写"), ("列出提纲，定下要回答的问题", "先写最难的那一节", "把全文连起来", "隔一天再读一遍，改定")),
    (re.compile(r"跑|健身|锻炼|减肥|游泳|打球|瘦"), ("定下哪几天去", "先去一次，轻一点", "照着定的日子去", "看看身体的反应，调一调")),
    (re.compile(r"学|读|看|课|书|教程|讲"), ("翻一遍目录，挑出要学的", "学第一块，做一点练习", "学完剩下的，记下不懂的", "合上书，自己讲一遍")),
    (re.compile(r"赛|项目|做|开发|网站|程序|机器人|参加|搭"), ("弄清要求，列出要做的几件", "先做出能跑的最小一版", "补上最缺的那一块", "找人看一遍，改完交出去")),
)
STEP_REST = ("想清楚做到什么样算成", "动手做第一块", "做完剩下的", "从头看一遍，收个尾")


def _step_weeks(horizon: str, now_iso: str | None) -> list[int]:
    """Weekly goals stay in this week, monthly ones spread to the end of the month, term goals over six weeks."""
    if horizon == "week":
        span = 0
    elif horizon == "month":
        try:
            at = datetime.fromisoformat(str(now_iso).replace("Z", "+00:00")).astimezone(get_zone("Asia/Shanghai")) if now_iso else datetime.now(get_zone("Asia/Shanghai"))
        except ValueError:
            at = datetime.now(get_zone("Asia/Shanghai"))
        span = min(3, (monthrange(at.year, at.month)[1] - at.day) // 7)
    else:
        span = 6
    return [int(step * span / 3 + 0.5) for step in range(4)]


def _deterministic_milestones(goal_title: str, horizon: str, weekly_minutes: int, now_iso: str | None = None) -> list[dict[str, Any]]:
    per_step = max(30, min(180, round(weekly_minutes / 2 / 15) * 15 or 60))
    words = next((names for pattern, names in STEP_WORDS if pattern.search(goal_title)), STEP_REST)
    weeks = _step_weeks(horizon, now_iso)
    return [
        {"title": f"{goal_title} · {name}", "week_offset": weeks[index], "slot": ("chen", "bu", "chen", "mu")[index], "estimate_minutes": per_step, "rationale": ""}
        for index, name in enumerate(words)
    ]


def _hours_text(minutes: int) -> str:
    hours, rest = divmod(int(minutes), 60)
    return f"{hours} 小时" + (f" {rest} 分" if rest else "") if hours else f"{rest} 分钟"


def decompose_goal(payload: object, *, profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """02: Decompose a long-term goal into phased milestones and check real weekly free capacity."""
    if not isinstance(payload, dict):
        raise ValueError("志向拆解参数必须是 JSON 对象")
    goal_title = _clean_str(payload.get("goal_title"), 80)
    if not goal_title:
        raise ValueError("请写下要拆解的志向名称")
    horizon = str(payload.get("horizon") or "month")
    if horizon not in {"week", "month", "term"}:
        horizon = "month"
    weekly_hours = payload.get("weekly_hours_hint", 4)
    if isinstance(weekly_hours, bool) or not isinstance(weekly_hours, (int, float)) or not (0.5 <= float(weekly_hours) <= 60):
        raise ValueError("每周投入小时数需在 0.5 到 60 之间")
    weekly_required = round(float(weekly_hours) * 60)

    mode = str(payload.get("mode") or "rules")
    if mode not in {"rules", "model"}:
        raise ValueError("mode 只能是 rules 或 model")
    snapshot = payload.get("snapshot")
    now_raw = payload.get("now")
    weekly_available = _extract_available_weekly_minutes(snapshot, now_raw) if snapshot else None

    milestones = _deterministic_milestones(goal_title, horizon, weekly_required, now_raw if isinstance(now_raw, str) else None)
    used_model = False
    if mode == "model" and deepseek_status().get("configured"):
        sys_prompt = (
            "你是司序的阶段目标拆解器。请把用户的长期目标拆成 3 到 5 个可落入具体周次与四时时段（chen=上午, wu=中午, bu=下午, mu=晚间）的步骤。"
            "只输出 JSON 对象 {\"milestones\":[{\"title\":\"简短步骤名\",\"week_offset\":0,\"slot\":\"chen|wu|bu|mu\",\"estimate_minutes\":60,\"rationale\":\"一句话原因\"}]}"
        )
        user_ctx = {
            "goal_title": goal_title,
            "horizon": horizon,
            "weekly_hours": float(weekly_hours),
            "target_date": _clean_str(payload.get("target_date"), 20),
            "weekly_available_minutes": weekly_available,
            "major": profile.get("major", "") if isinstance(profile, dict) else "",
        }
        raw = chat_json(sys_prompt, json.dumps(user_ctx, ensure_ascii=False), max_tokens=900)
        parsed = []
        for item in (raw.get("milestones") or [])[:6]:
            if not isinstance(item, dict):
                continue
            title = _clean_str(item.get("title"), 80)
            slot = str(item.get("slot") or "bu")
            if slot not in VALID_SLOTS:
                slot = "bu"
            try:
                mins = max(15, min(360, int(item.get("estimate_minutes") or 60)))
                w_off = max(0, min(16, int(item.get("week_offset") or 0)))
            except (ValueError, TypeError):
                mins, w_off = 60, 0
            if title:
                parsed.append({
                    "title": title,
                    "week_offset": w_off,
                    "slot": slot,
                    "estimate_minutes": mins,
                    "rationale": _clean_str(item.get("rationale"), 140),
                })
        if parsed:
            milestones = parsed
            used_model = True

    if weekly_available is None:
        feasible = True
        pressure_ratio = 0.0
        verdict = f"还没定作息，算不出这周空着多少。先按每周 {_hours_text(weekly_required)}拆成了 {len(milestones)} 步。"
    else:
        feasible = weekly_available >= weekly_required
        pressure_ratio = round(weekly_required / max(1, weekly_available), 2)
        if feasible and pressure_ratio <= 0.65:
            verdict = f"这周还空着约 {_hours_text(weekly_available)}，每周给它 {_hours_text(weekly_required)}，放得下。"
        elif feasible:
            verdict = f"这周只空着约 {_hours_text(weekly_available)}，它要占去 {int(pressure_ratio * 100)}%。放得下，但别的事就紧了。"
        else:
            verdict = f"这周只空着约 {_hours_text(weekly_available)}，还差 {_hours_text(weekly_required - weekly_available)}。少给它一点时间，或者先放下别的。"

    return {
        "goal_title": goal_title,
        "horizon": horizon,
        "mode": "model" if used_model else "rules",
        "weekly_required_minutes": weekly_required,
        "weekly_available_minutes": weekly_available,
        "feasible": feasible,
        "pressure_ratio": pressure_ratio,
        "verdict": verdict,
        "milestones": milestones,
    }


def simulate_scenarios(payload: object) -> dict[str, Any]:
    """06: Counterfactual time & conflict simulation (What-if) over real weekly snapshot v3."""
    if not isinstance(payload, dict):
        raise ValueError("推演请求必须是 JSON 对象")
    snapshot = payload.get("snapshot")
    if not isinstance(snapshot, dict) or not snapshot.get("daily_window"):
        raise ValueError("请先在「起居」设置每日作息范围后再进行方案推演。")
    validate_snapshot_v3(snapshot)
    scenarios_raw = payload.get("scenarios")
    if not isinstance(scenarios_raw, list) or not (1 <= len(scenarios_raw) <= 3):
        raise ValueError("请提供 1 到 3 个待对比方案")

    now_raw = payload.get("now") or snapshot["reference_time"]
    now_dt = _instant(now_raw, "now").astimezone(get_zone())
    now_iso = now_dt.isoformat()
    monday = _week_monday(now_dt.date())
    week_range = {"from": monday.isoformat(), "to": (monday + timedelta(days=6)).isoformat()}

    base_cap = check_scope_capacity({"snapshot": snapshot, "now": now_iso, "scope": "week"})
    base_cal = calendar_snapshot({"snapshot": snapshot, "range": week_range, "now": now_iso})
    base_free = int(base_cap.get("available_minutes") or 0)
    base_conflicts = len(base_cal.get("conflicts") or [])
    week_end_iso = f"{week_range['to']}T23:59:00+08:00"

    results: list[dict[str, Any]] = []
    for idx, item in enumerate(scenarios_raw):
        if not isinstance(item, dict):
            raise ValueError("方案格式无效")
        title = _clean_str(item.get("title"), 80) or f"方案 {idx + 1}"
        hours = item.get("weekly_hours", 4)
        if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not (0.5 <= float(hours) <= 60):
            raise ValueError(f"「{title}」的每周投入小时数需在 0.5 到 60 之间")
        needed_mins = round(float(hours) * 60)
        slot = str(item.get("preferred_slot") or "bu")
        if slot not in VALID_SLOTS:
            slot = "bu"

        sim_snap = deepcopy(snapshot)
        sim_snap["tasks"].append({
            "id": f"sim-task-{idx}",
            "title": title,
            "deadline_at": week_end_iso,
            "earliest_start_at": now_iso,
            "estimate_minutes": needed_mins,
            "splittable": True,
            "min_block_minutes": 45,
            "priority": 70,
            "status": "active",
            "location": None,
            "materials": [],
            "source_id": None,
            "evidence": [],
            "notes": ["方案推演试算项"],
        })
        fixed_blocks = item.get("fixed_blocks") if isinstance(item.get("fixed_blocks"), list) else []
        for b_idx, blk in enumerate(fixed_blocks[:5]):
            if isinstance(blk, dict) and blk.get("start_at") and blk.get("end_at"):
                sim_snap["events"].append({
                    "id": f"sim-ev-{idx}-{b_idx}",
                    "kind": "appointment",
                    "title": _clean_str(blk.get("title") or title, 80),
                    "start_at": blk["start_at"],
                    "end_at": blk["end_at"],
                    "location": None,
                    "status": "active",
                    "source_id": None,
                    "evidence": [],
                    "notes": ["推演固定时段"],
                })

        sim_cal = calendar_snapshot({"snapshot": sim_snap, "range": week_range, "now": now_iso})
        sim_cap = check_scope_capacity({"snapshot": sim_snap, "now": now_iso, "scope": "week"})
        rem_free = int(sim_cap.get("available_minutes") or 0)
        longest = int(sim_cap.get("longest_free_minutes") or 0)
        new_conflicts = max(0, len(sim_cal.get("conflicts") or []) - base_conflicts)
        placed_mins = sum(
            _minutes(_instant(w["start"], "start"), _instant(w["end"], "end"))
            for w in sim_cal.get("layers", {}).get("work", [])
            if w.get("task_id") == f"sim-task-{idx}"
        )
        shortfall = max(0, needed_mins - placed_mins)
        feasible = shortfall == 0 and new_conflicts == 0
        if not feasible or rem_free < 180:
            pressure = "超载"
        elif rem_free < max(360, base_free // 2):
            pressure = "紧凑"
        else:
            pressure = "轻松"

        delta = rem_free - base_free
        if shortfall > 0:
            summary = f"排不下，还差 {_hours_text(shortfall)}。" + (f"而且有 {new_conflicts} 处和别的安排撞上。" if new_conflicts else "")
        elif new_conflicts > 0:
            summary = f"时间够，但有 {new_conflicts} 处和别的安排撞上，得挪开一个。"
        else:
            summary = f"排得下，之后还空着约 {_hours_text(rem_free)}。"

        results.append({
            "id": _clean_str(item.get("id"), 40) or f"sc-{idx + 1}",
            "title": title,
            "weekly_minutes": needed_mins,
            "preferred_slot": slot,
            "remaining_free_minutes": rem_free,
            "free_delta_minutes": delta,
            "longest_free_minutes": longest,
            "shortfall_minutes": shortfall,
            "new_conflicts_count": new_conflicts,
            "feasible": feasible,
            "pressure_level": pressure,
            "tradeoff_summary": summary,
        })

    return {
        "baseline": {
            "available_minutes": base_free,
            "longest_free_minutes": int(base_cap.get("longest_free_minutes") or 0),
            "conflicts_count": base_conflicts,
            "range": week_range,
        },
        "results": results,
    }


def generate_weekly_report(
    payload: object,
    *,
    profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """08: Build an evidence-grounded Markdown weekly review from execution logs and tasks."""
    data = payload if isinstance(payload, dict) else {}
    snapshot = data.get("snapshot") if isinstance(data.get("snapshot"), dict) else None
    xieyi = data.get("xieyi") if isinstance(data.get("xieyi"), dict) else {}
    calibration = data.get("calibration") if isinstance(data.get("calibration"), list) else []
    now_raw = data.get("now")
    zone = get_zone()
    now_dt = _instant(now_raw, "now").astimezone(zone) if now_raw else datetime.now(zone)
    monday = _week_monday(now_dt.date())
    sunday = monday + timedelta(days=6)
    period = f"{monday.month}月{monday.day}日 — {sunday.month}月{sunday.day}日"

    fb = recompute_feedback_metrics(snapshot, xieyi, calibration, now_dt.isoformat(), profile=profile)
    goals = [g.get("title") for g in (xieyi.get("goals") or []) if isinstance(g, dict) and g.get("title")]
    if isinstance(profile, dict):
        for g in profile.get("primary_goals") or []:
            if g not in goals:
                goals.append(g)

    highlights = [
        f"近 7 天累计砚耕专注 {fb['study_7d_minutes']} 分钟（28 天活跃 {fb['active_days_28d']} 天）。",
        f"任务完成情况：已完成 {fb['completed_tasks']} 项，待完成 {fb['active_tasks']} 项，当前逾期 {fb['overdue_tasks']} 项，实际/预估耗时系数 ×{fb['optimism_factor']}。",
    ]
    if goals:
        highlights.append(f"志向对齐度：过去 28 天有 {fb['goal_alignment_pct']}% 的专注时长直接流向「{'、'.join(goals[:3])}」。")

    next_actions = [rec["action_hint"] for rec in fb["adaptive_recommendations"][:3] if rec.get("action_hint")]
    lines = [
        f"# 司序周报 · {period}",
        "",
        "## 本周节奏与实绩",
        *[f"- {h}" for h in highlights],
        "",
        "## 校准与下周建议",
        *[f"- **{rec['title']}**：{rec['detail']}" for rec in fb["adaptive_recommendations"]],
    ]
    return {
        "title": f"司序周报 · {period}",
        "period": period,
        "week_start": monday.isoformat(),
        "highlights": highlights,
        "next_week_actions": next_actions,
        "feedback": fb,
        "markdown": "\n".join(lines),
    }

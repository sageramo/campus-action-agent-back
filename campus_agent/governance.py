"""Personal Agent Governance layer (UI .128):
1. Quiet Path & Interruption Cost Model (C(t) vs U(e) gating)
2. Legible Intent Filtering & Audit Drawer (reasons + filtered_audit + rescue/mute)
3. Graduated Intern->Executive Trust Ladder (L1/L2 + permanent hard gates)
4. In-app Dropped Threads Scavenger (pending_meta, stale_handnote, dormant_wish, urgent_catch)
"""
from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import re
from typing import Any

from .snapshot import _instant
from .time_utils import get_zone

QUIET_MODES = ("strict", "balanced", "open")
MODE_OFFSETS = {"strict": 25, "balanced": 0, "open": -15}
TRUST_CATEGORIES = ("opportunity_capture", "light_todo", "goal_cloud")
HARD_GATES = ["modify_appointment", "introduce_conflict", "compress_sleep", "delete_task"]

_DAY_MS = 86_400_000
_MIN_MS = 60_000
_GENERAL_TAGS = ("竞赛", "奖学金", "科研", "实习", "报名", "答辩", "学术", "讲座", "招新")


def _clean_str(val: object, max_len: int = 120) -> str:
    return str(val or "").strip()[:max_len]


def default_governance() -> dict[str, Any]:
    return {
        "quiet_mode": "balanced",
        "muted_keywords": [],
        "filtered_audit": [],
        "gate_stats": {"interrupted": 0, "quiet_deferred": 0, "quiet_archived": 0},
        "gate_log": [],
        "thread_states": {},
        "trust": {
            "categories": {
                k: {"accepted": 0, "rejected": 0, "undone": 0, "level": 1}
                for k in TRUST_CATEGORIES
            },
            "hard_gates": list(HARD_GATES),
        },
    }


def normalize_governance(raw: object) -> dict[str, Any]:
    base = default_governance()
    if not isinstance(raw, dict):
        return base
    mode = str(raw.get("quiet_mode") or "balanced").strip().lower()
    base["quiet_mode"] = mode if mode in QUIET_MODES else "balanced"

    raw_muted = raw.get("muted_keywords")
    if isinstance(raw_muted, list):
        muted: list[str] = []
        seen: set[str] = set()
        for item in raw_muted:
            kw = _clean_str(item, 40)
            low = kw.lower()
            if kw and low not in seen:
                seen.add(low)
                muted.append(kw)
            if len(muted) >= 24:
                break
        base["muted_keywords"] = muted

    raw_audit = raw.get("filtered_audit")
    if isinstance(raw_audit, list):
        items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for entry in raw_audit[:30]:
            if not isinstance(entry, dict):
                continue
            title = _clean_str(entry.get("title"), 100)
            if not title:
                continue
            aid = _clean_str(entry.get("id"), 48) or f"fa-{hashlib.sha256(title.encode('utf-8')).hexdigest()[:10]}"
            if aid in seen_ids:
                continue
            seen_ids.add(aid)
            items.append({
                "id": aid,
                "title": title,
                "url": _clean_str(entry.get("url"), 300),
                "source_name": _clean_str(entry.get("source_name"), 60),
                "score": max(0, min(100, int(entry.get("score") or 0))),
                "reason": _clean_str(entry.get("reason"), 160),
                "checked_at": _clean_str(entry.get("checked_at"), 40),
            })
        base["filtered_audit"] = items

    raw_stats = raw.get("gate_stats")
    if isinstance(raw_stats, dict):
        base["gate_stats"] = {
            "interrupted": max(0, int(raw_stats.get("interrupted") or 0)),
            "quiet_deferred": max(0, int(raw_stats.get("quiet_deferred") or 0)),
            "quiet_archived": max(0, int(raw_stats.get("quiet_archived") or 0)),
        }

    raw_log = raw.get("gate_log")
    if isinstance(raw_log, list):
        logs: list[dict[str, Any]] = []
        for g in raw_log[:20]:
            if not isinstance(g, dict):
                continue
            logs.append({
                "at": _clean_str(g.get("at"), 40),
                "kind": _clean_str(g.get("kind"), 32),
                "title": _clean_str(g.get("title"), 80),
                "decision": _clean_str(g.get("decision"), 24),
                "urgency": max(0, min(100, int(g.get("urgency") or 0))),
                "cost": max(0, min(100, int(g.get("cost") or 0))),
                "reason": _clean_str(g.get("reason"), 140),
            })
        base["gate_log"] = logs

    raw_trust = raw.get("trust")
    if isinstance(raw_trust, dict) and isinstance(raw_trust.get("categories"), dict):
        cats = raw_trust["categories"]
        for key in TRUST_CATEGORIES:
            rec = cats.get(key)
            if isinstance(rec, dict):
                acc = max(0, int(rec.get("accepted") or 0))
                rej = max(0, int(rec.get("rejected") or 0))
                und = max(0, int(rec.get("undone") or 0))
                lvl = 2 if int(rec.get("level") or 1) == 2 and und == 0 else 1
                base["trust"]["categories"][key] = {
                    "accepted": acc,
                    "rejected": rej,
                    "undone": und,
                    "level": lvl,
                }

    raw_states = raw.get("thread_states")
    if isinstance(raw_states, dict):
        states: dict[str, dict[str, Any]] = {}
        for tid, rec in list(raw_states.items())[:200]:
            k = _clean_str(tid, 120)
            if not k or not isinstance(rec, dict):
                continue
            st = str(rec.get("state") or "").strip().lower()
            if st not in {"ignored", "snoozed"}:
                continue
            until = _clean_str(rec.get("until"), 40) or None if st == "snoozed" else None
            states[k] = {
                "state": st,
                "until": until,
                "updated_at": _clean_str(rec.get("updated_at"), 40),
            }
        base["thread_states"] = states
    return base


def set_thread_state(
    governance: dict[str, Any],
    thread_id: str,
    action: str,
    *,
    now_iso: str,
    days: int = 7,
) -> dict[str, Any]:
    gov = normalize_governance(governance)
    tid = _clean_str(thread_id, 120)
    if not tid:
        raise ValueError("请提供有效的 thread_id")
    states = gov["thread_states"]
    if action == "restore_thread":
        states.pop(tid, None)
        return gov
    if action == "ignore_thread":
        states[tid] = {"state": "ignored", "until": None, "updated_at": now_iso}
        return gov
    if action == "snooze_thread":
        d = max(1, min(30, int(days)))
        until_dt = _instant(now_iso, "now") + timedelta(days=d)
        states[tid] = {"state": "snoozed", "until": until_dt.replace(microsecond=0).isoformat(), "updated_at": now_iso}
        return gov
    raise ValueError("不支持的线头操作")


def _ms(iso: object) -> int | None:
    if not isinstance(iso, str) or len(iso) < 10:
        return None
    try:
        return int(_instant(iso, "ts").timestamp() * 1000)
    except ValueError:
        return None


def _hhmm_to_min(hhmm: object, default: int) -> int:
    if not isinstance(hhmm, str) or not re.fullmatch(r"\d{2}:\d{2}", hhmm):
        return default
    h, m = int(hhmm[:2]), int(hhmm[3:])
    return h * 60 + m


def _covers_day_min(start_min: int, end_min: int, now_min: int) -> bool:
    if end_min <= start_min:
        return False
    return start_min <= now_min < end_min


def compute_interruption_cost(
    snapshot: dict[str, Any] | None,
    focus: dict[str, Any] | None,
    now_ms: int,
    *,
    recent_pushes: int = 0,
    ignore_night_window: bool = False,
) -> dict[str, Any]:
    """Deterministic attention interruption cost C(t) in [0, 100]."""
    zone = get_zone()
    bj = datetime.fromtimestamp(now_ms / 1000, tz=zone)
    now_min = bj.hour * 60 + bj.minute
    wd = bj.isoweekday()
    today_ymd = bj.date().isoformat()

    cost = 0
    reasons: list[str] = []
    snap = snapshot if isinstance(snapshot, dict) else {}
    foc = focus if isinstance(focus, dict) else {}

    # 1. Daily sleep / inactive window check
    if not ignore_night_window:
        w_start, w_end = 7 * 60, 23 * 60
        for win in snap.get("daily_window") or []:
            if isinstance(win, dict) and wd in (win.get("weekdays") or []):
                w_start = _hhmm_to_min(win.get("start"), w_start)
                w_end = _hhmm_to_min(win.get("end"), w_end)
                break
        if w_end == 0:
            w_end = 24 * 60
        if now_min < w_start or now_min >= w_end:
            cost = max(cost, 85)
            reasons.append("不在日常作息唤醒时段内 (+85)")

    # 2. Routines (classes) or fixed appointments/events covering now_ms
    for r in snap.get("routines") or []:
        if not isinstance(r, dict):
            continue
        if wd not in (r.get("weekdays") or []):
            continue
        r_from = str(r.get("from") or "")[:10]
        r_until = str(r.get("until") or "")[:10]
        if r_from and today_ymd < r_from:
            continue
        if r_until and today_ymd > r_until:
            continue
        if today_ymd in (r.get("skip_dates") or []):
            continue
        s_m = _hhmm_to_min(r.get("start"), -1)
        e_m = _hhmm_to_min(r.get("end"), -1)
        if s_m >= 0 and e_m > s_m and _covers_day_min(s_m, e_m, now_min):
            cost = max(cost, 75)
            reasons.append(f"正在「{r.get('title') or '日常课表'}」时段 (+75)")
            break

    for ev in snap.get("events") or []:
        if not isinstance(ev, dict) or ev.get("status") not in (None, "active"):
            continue
        s_ms, e_ms = _ms(ev.get("start_at")), _ms(ev.get("end_at"))
        if s_ms is not None and e_ms is not None and s_ms <= now_ms < e_ms:
            cost = max(cost, 75)
            reasons.append(f"正在「{ev.get('title') or '日程事件'}」中 (+75)")
            break

    # 3. Focus common windows / explicit energy states
    win_key = "weekend" if wd >= 6 else "weekday"
    cw = (foc.get("common_windows") or {}).get(win_key) if isinstance(foc.get("common_windows"), dict) else None
    if isinstance(cw, dict) and cw.get("enabled"):
        s_m = _hhmm_to_min(cw.get("start"), -1)
        e_m = _hhmm_to_min(cw.get("end"), -1)
        if s_m >= 0 and e_m > s_m and _covers_day_min(s_m, e_m, now_min):
            cost = max(cost, 65)
            reasons.append("处于常用深度专注时段 (+65)")

    for st in foc.get("states") or []:
        if not isinstance(st, dict) or st.get("kind") not in ("rest", "low_energy"):
            continue
        s_ms, e_ms = _ms(st.get("start_at")), _ms(st.get("end_at"))
        if s_ms is not None and e_ms is not None and s_ms <= now_ms < e_ms:
            cost = max(cost, 55)
            reasons.append("标记了休整/低精力状态 (+55)")
            break

    if recent_pushes >= 1:
        cost = min(100, cost + 25)
        reasons.append("本轮已触达，防连续打扰冷却 (+25)")

    if not reasons:
        reasons.append("当前为空闲留白时段 (0)")

    state_label = "深度专注 / 休息中" if cost >= 65 else ("略忙碌" if cost >= 35 else "适合触达")
    return {"cost": min(100, cost), "state_label": state_label, "reasons": reasons}


def evaluate_interruption_gate(
    event: dict[str, Any],
    *,
    snapshot: dict[str, Any] | None,
    focus: dict[str, Any] | None,
    governance: dict[str, Any] | None,
    now_ms: int,
    recent_pushes: int = 0,
) -> dict[str, Any]:
    """Compare event urgency U(e) against interruption cost C(t) + mode offset."""
    gov = normalize_governance(governance)
    kind = str(event.get("kind") or "opportunity")
    title = _clean_str(event.get("title") or kind, 80)
    minutes_left = event.get("minutes_left")

    cost_info = compute_interruption_cost(
        snapshot,
        focus,
        now_ms,
        recent_pushes=recent_pushes,
        ignore_night_window=(kind == "daily_digest"),
    )
    cost = cost_info["cost"]

    if kind in ("deadline_alert", "reminder"):
        if minutes_left is not None and minutes_left <= 45:
            return {
                "decision": "interrupt",
                "urgency": 100,
                "cost": cost,
                "kind": kind,
                "title": title,
                "reason": "距截止/开始不足 45 分钟，硬阈值穿透静默直接提醒。",
            }
        if minutes_left is None:
            urgency = 75
        elif minutes_left <= 60:
            urgency = 98
        elif minutes_left <= 120:
            urgency = 90
        elif minutes_left <= 180:
            urgency = 78
        elif minutes_left <= 360:
            urgency = 62
        else:
            urgency = 45
    elif kind == "daily_digest":
        urgency = 75
    elif kind == "dropped_thread":
        return {
            "decision": "quiet_archive",
            "urgency": 30,
            "cost": cost,
            "kind": kind,
            "title": title,
            "reason": "站内悬空线头默认走静默路经，沉淀到「拾遗清点」等你查看。",
        }
    else:
        score = int(event.get("score") or 40)
        urgency = min(75, max(0, score)) + (15 if minutes_left is not None and minutes_left <= 24 * 60 else 0)

    mode_offset = MODE_OFFSETS.get(gov["quiet_mode"], 0)
    effective_cost = max(0, min(100, cost + mode_offset))
    margin = urgency - effective_cost

    if margin >= 10:
        decision = "interrupt"
        reason = f"触达收益({urgency}) 高于打断代价({effective_cost})，即时推送。"
    elif cost >= 55 and urgency >= 45:
        decision = "defer_to_digest"
        reason = f"当前处于{cost_info['state_label']}（代价 {cost}），已转入静默缓推，保留到下次简报。"
    else:
        decision = "quiet_archive"
        reason = f"收益({urgency}) 未越过静默门槛({effective_cost})，静默归档不打扰。"

    return {
        "decision": decision,
        "urgency": urgency,
        "cost": cost,
        "kind": kind,
        "title": title,
        "reason": reason,
    }


def record_gate_decision(governance: dict[str, Any], gate_result: dict[str, Any], *, at_iso: str = "") -> dict[str, Any]:
    gov = normalize_governance(governance)
    dec = gate_result.get("decision")
    if dec == "interrupt":
        gov["gate_stats"]["interrupted"] += 1
    elif dec == "defer_to_digest":
        gov["gate_stats"]["quiet_deferred"] += 1
    else:
        gov["gate_stats"]["quiet_archived"] += 1
    gov["gate_log"].insert(0, {
        "at": _clean_str(at_iso, 40),
        "kind": _clean_str(gate_result.get("kind"), 32),
        "title": _clean_str(gate_result.get("title"), 80),
        "decision": _clean_str(dec, 24),
        "urgency": int(gate_result.get("urgency") or 0),
        "cost": int(gate_result.get("cost") or 0),
        "reason": _clean_str(gate_result.get("reason"), 140),
    })
    gov["gate_log"] = gov["gate_log"][:20]
    return gov


def explain_entry_score(
    entry: dict[str, str],
    keywords: list[str],
    profile: dict[str, Any],
    xieyi_goals: list[str],
    muted_keywords: list[str] | None = None,
) -> dict[str, Any]:
    """Score an external RSS/HTML entry and produce transparent explanation + filter reason."""
    haystack = f"{entry.get('title', '')} {entry.get('summary', '')}".lower()
    for muted in muted_keywords or []:
        m = str(muted).strip()
        if len(m) >= 2 and m.lower() in haystack:
            return {
                "score": 0,
                "matched": [],
                "reasons": [],
                "passed": False,
                "filter_reason": f"命中已屏蔽关键词「{m}」",
            }

    score = 0
    matched: list[str] = []
    reasons: list[str] = []

    for kw in keywords:
        clean_kw = str(kw).strip()
        if clean_kw and clean_kw.lower() in haystack:
            score += 45
            matched.append(clean_kw)
            reasons.append(f"命中订阅关键词「{clean_kw}」(+45)")

    for term in [*(profile.get("primary_goals") or []), *(profile.get("interests") or []), profile.get("major") or "", *xieyi_goals]:
        clean = str(term).strip()
        if len(clean) >= 2 and clean.lower() in haystack:
            score += 35
            if clean not in matched:
                matched.append(clean)
                reasons.append(f"契合个人方向「{clean}」(+35)")

    general_hits = [g for g in _GENERAL_TAGS if g in haystack]
    for g in general_hits:
        score += 12
    if general_hits:
        reasons.append(f"含校园通用标签「{'、'.join(general_hits[:2])}」(+{min(36, len(general_hits) * 12)})")

    score = min(100, score)
    passed = score >= 25
    filter_reason = "" if passed else (
        f"相关度仅 {score} 分（低于 25 分门槛，仅含浅层通用词）" if score > 0 else "与当前专业、青云目标及订阅关键词均未匹配"
    )
    return {
        "score": score,
        "matched": matched[:4],
        "reasons": reasons[:4],
        "passed": passed,
        "filter_reason": filter_reason,
    }


def record_filtered_audit(
    governance: dict[str, Any],
    entry: dict[str, str],
    *,
    sub_name: str,
    score: int,
    reason: str,
    checked_at: str,
) -> dict[str, Any]:
    gov = normalize_governance(governance)
    title = _clean_str(entry.get("title"), 100)
    if not title:
        return gov
    url = _clean_str(entry.get("url"), 300)
    aid = f"fa-{hashlib.sha256(f'{url}|{title}'.encode('utf-8')).hexdigest()[:12]}"
    existing = [x for x in gov["filtered_audit"] if x["id"] != aid]
    existing.insert(0, {
        "id": aid,
        "title": title,
        "url": url,
        "source_name": _clean_str(sub_name, 60),
        "score": max(0, min(100, int(score))),
        "reason": _clean_str(reason, 160),
        "checked_at": _clean_str(checked_at, 40),
    })
    gov["filtered_audit"] = existing[:30]
    return gov


def mute_keyword(governance: dict[str, Any], keyword: object) -> dict[str, Any]:
    gov = normalize_governance(governance)
    clean = _clean_str(keyword, 40)
    if clean and clean.lower() not in {k.lower() for k in gov["muted_keywords"]}:
        gov["muted_keywords"] = [clean, *gov["muted_keywords"]][:24]
    return gov


def unmute_keyword(governance: dict[str, Any], keyword: object) -> dict[str, Any]:
    gov = normalize_governance(governance)
    low = _clean_str(keyword, 40).lower()
    gov["muted_keywords"] = [k for k in gov["muted_keywords"] if k.lower() != low]
    return gov


def pop_audit_item(governance: dict[str, Any], audit_id: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    gov = normalize_governance(governance)
    found = None
    kept: list[dict[str, Any]] = []
    for item in gov["filtered_audit"]:
        if item["id"] == audit_id and found is None:
            found = item
        else:
            kept.append(item)
    gov["filtered_audit"] = kept
    return gov, found


def trust_status(governance: dict[str, Any]) -> dict[str, Any]:
    gov = normalize_governance(governance)
    cats = gov["trust"]["categories"]
    out: dict[str, Any] = {}
    for key in TRUST_CATEGORIES:
        rec = cats[key]
        total = rec["accepted"] + rec["rejected"]
        rate = round(rec["accepted"] / total, 3) if total else 0.0
        eligible_l2 = rec["accepted"] >= 5 and rate >= 0.8 and rec["undone"] == 0
        out[key] = {
            **rec,
            "total": total,
            "accept_rate": rate,
            "eligible_l2": eligible_l2,
        }
    return {"categories": out, "hard_gates": list(HARD_GATES)}


def record_trust_outcome(governance: dict[str, Any], category: str, outcome: str) -> dict[str, Any]:
    gov = normalize_governance(governance)
    if category not in TRUST_CATEGORIES:
        raise ValueError(f"不支持的信任类别：{category}")
    rec = gov["trust"]["categories"][category]
    if outcome == "accept":
        rec["accepted"] += 1
    elif outcome == "reject":
        rec["rejected"] += 1
    elif outcome == "undo":
        rec["undone"] += 1
        rec["level"] = 1
    else:
        raise ValueError("outcome 只能是 accept、reject 或 undo")
    return gov


def set_trust_level(governance: dict[str, Any], category: str, level: int) -> dict[str, Any]:
    gov = normalize_governance(governance)
    if category not in TRUST_CATEGORIES:
        raise ValueError(f"不支持的信任类别：{category}")
    status = trust_status(gov)["categories"][category]
    lvl = int(level)
    if lvl not in (1, 2):
        raise ValueError("level 只能是 1（见习）或 2（熟手）")
    if lvl == 2 and not status["eligible_l2"]:
        raise ValueError("该类别尚未达到 L2 解锁门槛（需累计采纳 >= 5 次、采纳率 >= 80% 且近期无撤回）")
    gov["trust"]["categories"][category]["level"] = lvl
    return gov


def _shared_bigrams(a: str, b: str) -> int:
    clean = lambda s: re.sub(r"[\s，。、；：！？,.!?()（）「」【】\-]+", "", str(s).lower())
    ca, cb = clean(a), clean(b)
    if len(ca) < 2 or len(cb) < 2:
        return 0
    ga = {ca[i : i + 2] for i in range(len(ca) - 1)}
    gb = {cb[i : i + 2] for i in range(len(cb) - 1)}
    return len(ga & gb)


def _is_thread_suppressed(thread_id: str, gov: dict[str, Any], now_ms: int) -> bool:
    rec = (gov.get("thread_states") or {}).get(thread_id)
    if not isinstance(rec, dict):
        return False
    st = rec.get("state")
    if st == "ignored":
        return True
    if st == "snoozed":
        until_ms = _ms(rec.get("until"))
        return until_ms is not None and now_ms < until_ms
    return False


def collect_dropped_threads(
    snapshot: dict[str, Any] | None,
    xieyi: dict[str, Any] | None,
    inbox: list[dict[str, Any]] | None,
    now_ms: int,
    *,
    governance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Collect this week's loose threads and cross-week carryover items without dropping dormant ages."""
    zone = get_zone()
    bj_now = datetime.fromtimestamp(now_ms / 1000, tz=zone)
    today_ymd = bj_now.date().isoformat()
    week_start_date = bj_now.date() - timedelta(days=bj_now.isoweekday() - 1)
    week_start_ymd = week_start_date.isoformat()
    prev_week_start_ymd = (week_start_date - timedelta(days=7)).isoformat()
    week_start_ms = int(datetime.combine(week_start_date, datetime.min.time(), tzinfo=zone).timestamp() * 1000)

    gov = normalize_governance(governance)
    snap = snapshot if isinstance(snapshot, dict) else {}
    xy = xieyi if isinstance(xieyi, dict) else {}
    slots = xy.get("slots") if isinstance(xy.get("slots"), dict) else {}
    active_goals = [str(g.get("title") or "") for g in (xy.get("goals") or []) if isinstance(g, dict) and not g.get("done")]

    this_week: list[dict[str, Any]] = []
    carryover: list[dict[str, Any]] = []

    def _emit(item: dict[str, Any], bucket: str) -> None:
        if _is_thread_suppressed(item["id"], gov, now_ms):
            return
        item["bucket"] = bucket
        (this_week if bucket == "this_week" else carryover).append(item)

    # 1. Unread caught opportunities whose deadline is inside 48h rolling window (always surfaced in this_week)
    for item in inbox or []:
        if not isinstance(item, dict) or item.get("kind") != "opportunity" or item.get("status") != "unread":
            continue
        dl_iso = ((item.get("payload") or {}).get("suggested_task") or {}).get("deadline_at")
        dl_ms = _ms(dl_iso)
        if dl_ms is not None and now_ms <= dl_ms <= now_ms + 48 * 3600_000:
            hours_left = max(1, round((dl_ms - now_ms) / 3600_000))
            _emit({
                "id": f"dt-catch-{item.get('id')}",
                "kind": "urgent_catch",
                "ref_id": str(item.get("id")),
                "title": _clean_str(item.get("title"), 80),
                "reason": f"待收里的机会还有约 {hours_left} 小时截止，尚未收进砚池",
                "urgency": 90,
                "age_days": 0,
                "created_at": item.get("created_at"),
                "actions": [{"act": "catch_in", "label": "收进砚池"}, {"act": "dismiss_catch", "label": "不必理会"}],
            }, "this_week")

    # 2. Stale undone 手札 notes: current week -> this_week; previous week -> carryover
    for note in xy.get("notes") or []:
        if not isinstance(note, dict) or note.get("done") or note.get("promotedTaskId") or note.get("dismissed"):
            continue
        ndate = str(note.get("date") or "")
        if prev_week_start_ymd <= ndate < today_ymd:
            bucket = "this_week" if ndate >= week_start_ymd else "carryover"
            note_day = datetime.fromisoformat(f"{ndate}T00:00:00+08:00")
            age_days = max(1, int((bj_now.date() - note_day.date()).days))
            _emit({
                "id": f"dt-note-{note.get('id')}",
                "kind": "stale_handnote",
                "ref_id": str(note.get("id")),
                "title": _clean_str(note.get("title"), 80),
                "reason": f"手札 {ndate} 记下后尚未勾选，也未顺延",
                "urgency": 75 if bucket == "this_week" else 68,
                "age_days": age_days,
                "created_at": None,
                "actions": [
                    {"act": "defer_tomorrow", "label": "顺延明天"},
                    {"act": "complete_note", "label": "已做完"},
                    {"act": "drop_note", "label": "不了了之"},
                ],
            }, bucket)

    # 2b. Unified personal/slotted active tasks dated in this week or previous week before today
    for task in snap.get("tasks") or []:
        if not isinstance(task, dict) or task.get("status") != "active":
            continue
        tid = str(task.get("id") or "")
        notes = task.get("notes") or []
        is_personal = any(isinstance(n, str) and "个人" in n for n in notes)
        if not is_personal and tid not in slots:
            continue
        iso = task.get("earliest_start_at") or task.get("deadline_at")
        iso_ms = _ms(iso)
        if iso_ms is None:
            continue
        ndate_d = datetime.fromtimestamp(iso_ms / 1000, tz=zone).date()
        ndate = ndate_d.isoformat()
        if prev_week_start_ymd <= ndate < today_ymd:
            bucket = "this_week" if ndate >= week_start_ymd else "carryover"
            age_days = max(1, int((bj_now.date() - ndate_d).days))
            _emit({
                "id": f"dt-task-{tid}",
                "kind": "stale_handnote",
                "ref_id": tid,
                "title": _clean_str(task.get("title"), 80),
                "reason": f"手札 {ndate} 记下后尚未勾选，也未顺延",
                "urgency": 75 if bucket == "this_week" else 68,
                "age_days": age_days,
                "created_at": task.get("created_at") or task.get("first_seen_at"),
                "actions": [
                    {"act": "defer_tomorrow", "label": "顺延明天"},
                    {"act": "complete_note", "label": "已做完"},
                    {"act": "drop_note", "label": "不了了之"},
                ],
            }, bucket)

    # 3. Active tasks missing deadline_at older than 48h since created_at (or legacy first_seen_at)
    for task in snap.get("tasks") or []:
        if not isinstance(task, dict) or task.get("status") != "active" or task.get("deadline_at"):
            continue
        tid = str(task.get("id") or "")
        notes = task.get("notes") or []
        is_personal = any(isinstance(n, str) and "个人" in n for n in notes)
        if is_personal or tid in slots:
            continue
        anchor_iso = task.get("created_at") or task.get("first_seen_at")
        anchor_ms = _ms(anchor_iso)
        if anchor_ms is not None and (now_ms - anchor_ms) >= 2 * _DAY_MS:
            days_old = max(2, int((now_ms - anchor_ms) // _DAY_MS))
            bucket = "this_week" if anchor_ms >= week_start_ms else "carryover"
            _emit({
                "id": f"dt-meta-{tid}",
                "kind": "pending_meta",
                "ref_id": tid,
                "title": _clean_str(task.get("title"), 80),
                "reason": f"已在「待书」搁置 {days_old} 天，仍缺截止时间",
                "urgency": 60 if bucket == "this_week" else 56,
                "age_days": days_old,
                "created_at": anchor_iso,
                "actions": [{"act": "open_item", "label": "去笔墨补全"}],
            }, bucket)

    # 4. Dormant 草堂拾遗 wishes: continuous cross-week age, bucketed by creation week
    for wish in xy.get("wishes") or []:
        if not isinstance(wish, dict) or wish.get("status") != "open":
            continue
        if wish.get("dismissedAt"):
            continue
        snoozed_until = wish.get("snoozedUntil")
        if isinstance(snoozed_until, (int, float)) and now_ms < int(snoozed_until):
            continue
        raw_created = wish.get("createdAt")
        if raw_created is None:
            continue
        created_ms = int(raw_created)
        age_days = max(0.0, (now_ms - created_ms) / _DAY_MS)
        goal_hit = next((g for g in active_goals if _shared_bigrams(wish.get("title", ""), g) >= 2), "")
        if age_days >= 5.0 or (goal_hit and age_days >= 1.0):
            days_int = max(1, int(age_days))
            bucket = "this_week" if created_ms >= week_start_ms else "carryover"
            reason = f"与青云之志「{goal_hit[:18]}」相关，已放 {days_int} 天" if goal_hit else f"在「草堂拾遗」放了 {days_int} 天，尚未安排"
            created_iso = datetime.fromtimestamp(created_ms / 1000, tz=zone).replace(microsecond=0).isoformat()
            _emit({
                "id": f"dt-wish-{wish.get('id')}",
                "kind": "dormant_wish",
                "ref_id": str(wish.get("id")),
                "title": _clean_str(wish.get("title"), 80),
                "reason": reason,
                "urgency": 55 if goal_hit else 40,
                "age_days": days_int,
                "created_at": created_iso,
                "actions": [
                    {"act": "schedule_wish", "label": "明天开始做"},
                    {"act": "done_wish", "label": "了却"},
                    {"act": "ignore_thread", "label": "不再提示"},
                ],
            }, bucket)

    this_week.sort(key=lambda t: (t["urgency"], t.get("age_days", 0)), reverse=True)
    carryover.sort(key=lambda t: (t["urgency"], t.get("age_days", 0)), reverse=True)
    this_week = this_week[:12]
    carryover = carryover[:12]
    return {
        "week_start": week_start_ymd,
        "this_week": this_week,
        "carryover": carryover,
        "summary": {
            "week_start": week_start_ymd,
            "this_week_count": len(this_week),
            "carryover_count": len(carryover),
        },
    }


def detect_dropped_threads(
    snapshot: dict[str, Any] | None,
    xieyi: dict[str, Any] | None,
    inbox: list[dict[str, Any]] | None,
    now_ms: int,
    *,
    governance: dict[str, Any] | None = None,
    include_carryover: bool = False,
) -> list[dict[str, Any]]:
    """Scan strictly in-app data for unfinished / forgotten loose threads."""
    collected = collect_dropped_threads(snapshot, xieyi, inbox, now_ms, governance=governance)
    if include_carryover:
        return [*collected["this_week"], *collected["carryover"]]
    return collected["this_week"]

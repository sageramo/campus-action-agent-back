"""Deterministic converter from local `cuc-cli --json` outputs to Sixu Snapshot v3 items.

All CUC CAS authentication and HTTP scraping stays strictly on the user's own device inside
`cuc-cli`. This module only transforms already-fetched timetable/LMS/exam JSON (no passwords,
no cookies, no outbound network requests).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import hashlib
import re
from typing import Any

from .time_utils import get_zone

# Default CUC undergraduate class period times when `periods` is absent from input JSON.
DEFAULT_CUC_PERIODS: dict[int, tuple[str, str]] = {
    1: ("08:00", "08:45"),
    2: ("08:50", "09:35"),
    3: ("09:50", "10:35"),
    4: ("10:40", "11:25"),
    5: ("11:30", "12:15"),
    6: ("13:30", "14:15"),
    7: ("14:20", "15:05"),
    8: ("15:20", "16:05"),
    9: ("16:10", "16:55"),
    10: ("17:00", "17:45"),
    11: ("18:30", "19:15"),
    12: ("19:20", "20:05"),
}

CLOCK_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def _pad_hhmm(raw: object) -> str | None:
    text = str(raw or "").strip()
    m = CLOCK_RE.match(text)
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if h == 24 and mi == 0:
        return "24:00"
    if 0 <= h <= 23 and 0 <= mi <= 59:
        return f"{h:02d}:{mi:02d}"
    return None


def _iso_bj(raw: object) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        ts = float(raw)
        if ts > 1e12:
            ts /= 1000.0
        dt = datetime.fromtimestamp(ts, tz=get_zone())
        return dt.replace(microsecond=0).isoformat()
    text = str(raw).strip()
    if not text:
        return None
    # Normalize "YYYY-MM-DD HH:MM(:SS)" or ISO string into "+08:00" RFC 3339
    normalized = text.replace(" ", "T") if len(text) >= 16 and text[10] == " " else text
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", normalized):
            return f"{normalized}T23:59:00+08:00"
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=get_zone())
    else:
        dt = dt.astimezone(get_zone())
    return dt.replace(microsecond=0).isoformat()


def _monday_of(day: date) -> date:
    return day - timedelta(days=day.isoweekday() - 1)


def _resolve_term_start(payload: dict[str, Any], current: dict[str, Any] | None) -> date:
    for candidate in (
        payload.get("term_start"),
        payload.get("termStart"),
        current.get("termStart") if isinstance(current, dict) else None,
        current.get("term_start") if isinstance(current, dict) else None,
    ):
        if isinstance(candidate, str) and len(candidate.strip()) >= 10:
            try:
                return _monday_of(date.fromisoformat(candidate.strip()[:10]))
            except ValueError:
                pass
    if isinstance(current, dict) and isinstance(current.get("week"), dict):
        w = current["week"]
        wnum = w.get("number")
        wdate = w.get("date")
        if isinstance(wnum, int) and wnum >= 1 and isinstance(wdate, str) and len(wdate) >= 10:
            try:
                cur_mon = _monday_of(date.fromisoformat(wdate[:10]))
                return cur_mon - timedelta(days=(wnum - 1) * 7)
            except ValueError:
                pass
    return _monday_of(datetime.now(get_zone()).date())


def _extract_periods(tt_block: dict[str, Any] | None) -> dict[int, tuple[str, str]]:
    table = dict(DEFAULT_CUC_PERIODS)
    if not isinstance(tt_block, dict):
        return table
    periods = tt_block.get("periods")
    if isinstance(periods, list):
        for p in periods:
            if not isinstance(p, dict):
                continue
            idx = p.get("index")
            st = _pad_hhmm(p.get("start"))
            en = _pad_hhmm(p.get("end"))
            if isinstance(idx, int) and 1 <= idx <= 20 and st and en and en > st:
                table[idx] = (st, en)
    elif isinstance(periods, dict):
        for k, p in periods.items():
            if not (str(k).isdigit() and isinstance(p, dict)):
                continue
            idx = int(k)
            st = _pad_hhmm(p.get("start"))
            en = _pad_hhmm(p.get("end"))
            if 1 <= idx <= 20 and st and en and en > st:
                table[idx] = (st, en)
    return table


def _unpack_sections(raw: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Accept either a combined bundle or any raw single `cuc ... --json` payload."""
    current = raw.get("current") if isinstance(raw.get("current"), dict) else None
    tt = raw.get("timetable") if isinstance(raw.get("timetable"), dict) else None
    todos = raw.get("todos") if isinstance(raw.get("todos"), dict) else None
    exams = raw.get("exams") if isinstance(raw.get("exams"), dict) else None

    if not any((tt, todos, exams)):
        # Auto-detect single raw CLI JSON output
        if isinstance(raw.get("slots"), list) or isinstance(raw.get("courses"), list) and "periods" in raw:
            tt = raw
        elif isinstance(raw.get("items"), list):
            sample = next((x for x in raw["items"] if isinstance(x, dict)), {})
            if "endTime" in sample and "startTime" not in sample:
                todos = raw
            elif "startTime" in sample or "examType" in sample:
                exams = raw
            else:
                todos = raw
    return current, tt, todos, exams


def _stable_id(prefix: str, seed: str) -> str:
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:10]
    return f"{prefix}-{digest}"


def _convert_slots(slots: list[Any], periods: dict[int, tuple[str, str]], term_start: date, skipped: list[str]) -> list[dict[str, Any]]:
    routines: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for slot in slots:
        if not isinstance(slot, dict):
            continue
        title = str(slot.get("displayName") or slot.get("courseName") or "").strip()[:200]
        weekday = slot.get("weekday")
        if not title or not isinstance(weekday, int) or not (1 <= weekday <= 7):
            skipped.append(title or "未命名课程")
            continue
        sp = slot.get("startPeriod")
        ep = slot.get("endPeriod") or sp
        start = _pad_hhmm(slot.get("startTime") or slot.get("start"))
        end = _pad_hhmm(slot.get("endTime") or slot.get("end"))
        if (not start or not end) and isinstance(sp, int) and isinstance(ep, int):
            p_start = periods.get(sp)
            p_end = periods.get(ep)
            if p_start and p_end:
                start, end = p_start[0], p_end[1]
        if not start or not end or end <= start:
            skipped.append(title)
            continue

        raw_weeks = slot.get("weeks")
        weeks = sorted({int(w) for w in raw_weeks if isinstance(w, int) and 1 <= w <= 30}) if isinstance(raw_weeks, list) else []
        if not weeks:
            weeks = list(range(1, 17))
        min_w, max_w = weeks[0], weeks[-1]
        all_odd = len(weeks) >= 2 and all(w % 2 == 1 for w in weeks)
        all_even = len(weeks) >= 2 and all(w % 2 == 0 for w in weeks)
        interval = 2 if (all_odd or all_even) else 1

        step = interval
        expected_weeks = set(range(min_w, max_w + 1, step))
        missing_weeks = sorted(expected_weeks - set(weeks))
        skip_dates = [(term_start + timedelta(days=(w - 1) * 7 + (weekday - 1))).isoformat() for w in missing_weeks]

        first_monday = term_start + timedelta(days=(min_w - 1) * 7)
        last_sunday = term_start + timedelta(days=(max_w - 1) * 7 + 6)
        loc_parts = [str(slot.get(k) or "").strip() for k in ("location", "building") if slot.get(k)]
        location = loc_parts[0][:120] if loc_parts else None

        seed = str(slot.get("key") or f"{title}|{weekday}|{start}|{end}|{location or ''}")
        rid = _stable_id("cuc-r", seed)
        if rid in seen_ids:
            continue
        seen_ids.add(rid)
        routines.append({
            "id": rid,
            "title": title,
            "weekdays": [weekday],
            "start": start,
            "end": end,
            "from": first_monday.isoformat(),
            "until": last_sunday.isoformat(),
            "week_interval": interval,
            "skip_dates": skip_dates,
            "location": location,
            "source_id": "src-cuc-cli",
        })
    return routines


def _convert_todos(items: list[Any], skipped: list[str]) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_title = str(item.get("title") or "").strip()
        course_name = str(item.get("courseName") or "").strip()
        if not raw_title:
            continue
        if item.get("isLocked"):
            skipped.append(f"{raw_title}（已锁定）")
            continue
        deadline = _iso_bj(item.get("endTime"))
        if not deadline:
            skipped.append(f"{raw_title}（缺少截止时刻）")
            continue
        if course_name and course_name not in raw_title:
            full_title = f"[{course_name}] {raw_title}"[:200]
        else:
            full_title = raw_title[:200]
        tid = f"cuc-lms-{item['id']}" if item.get("id") is not None else _stable_id("cuc-lms", f"{course_name}|{raw_title}|{deadline}")
        if tid in seen_ids:
            continue
        seen_ids.add(tid)
        notes = ["畅课同步"] + ([course_name[:60]] if course_name else [])
        tasks.append({
            "id": tid,
            "title": full_title,
            "deadline_at": deadline,
            "estimate_minutes": None,
            "splittable": True,
            "min_block_minutes": None,
            "earliest_start_at": None,
            "priority": None,
            "status": "active",
            "location": None,
            "materials": [],
            "source_id": "src-cuc-cli",
            "evidence": [],
            "notes": notes,
        })
    return tasks


def _convert_exams(items: list[Any], skipped: list[str]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("isClosed"):
            continue
        raw_title = str(item.get("title") or item.get("courseName") or "").strip()
        course_name = str(item.get("courseName") or "").strip()
        if not raw_title:
            continue
        start_at = _iso_bj(item.get("startTime") or item.get("examStartTime"))
        end_at = _iso_bj(item.get("endTime") or item.get("examEndTime"))
        if not start_at:
            skipped.append(f"考试 {raw_title}（缺开考时间）")
            continue
        if not end_at or end_at <= start_at:
            dt_start = datetime.fromisoformat(start_at)
            end_at = (dt_start + timedelta(minutes=120)).isoformat()
        title = f"考试｜{course_name + ' ' if course_name and course_name not in raw_title else ''}{raw_title}"[:200]
        eid = f"cuc-exam-{item['id']}" if item.get("id") is not None else _stable_id("cuc-exam", f"{title}|{start_at}")
        if eid in seen_ids:
            continue
        seen_ids.add(eid)
        loc = str(item.get("location") or item.get("room") or "").strip()[:120] or None
        events.append({
            "id": eid,
            "kind": "appointment",
            "title": title,
            "start_at": start_at,
            "end_at": end_at,
            "location": loc,
            "status": "active",
            "source_id": "src-cuc-cli",
            "evidence": [],
            "notes": ["畅课/教务考试"],
        })
    return events


def convert_cuc_cli_payload(payload: object) -> dict[str, Any]:
    """Convert raw `cuc-cli --json` data into Snapshot v3 routines/tasks/events."""
    if not isinstance(payload, dict):
        raise ValueError("导入内容必须是 JSON 对象（来自 cuc-cli --json 输出）")
    current, tt, todos, exams = _unpack_sections(payload)
    if not any((tt, todos, exams)):
        raise ValueError("没有认出 cuc-cli 课表（slots）或畅课作业/考试（items）数据，请检查导出文件")

    term_start = _resolve_term_start(payload, current)
    periods = _extract_periods(tt)
    skipped: list[str] = []

    routines = _convert_slots(list(tt.get("slots") or []), periods, term_start, skipped) if isinstance(tt, dict) else []
    tasks = _convert_todos(list(todos.get("items") or []), skipped) if isinstance(todos, dict) else []
    events = _convert_exams(list(exams.get("items") or []), skipped) if isinstance(exams, dict) else []

    now_iso = datetime.now(get_zone()).replace(microsecond=0).isoformat()
    source = {
        "id": "src-cuc-cli",
        "kind": "timetable",
        "text": "cuc-cli 本地同步（课表与畅课）",
        "published_at": now_iso,
    }
    return {
        "source": source,
        "routines": routines,
        "tasks": tasks,
        "events": events,
        "term_start": term_start.isoformat(),
        "summary": {
            "routines": len(routines),
            "tasks": len(tasks),
            "events": len(events),
            "skipped": skipped,
        },
    }

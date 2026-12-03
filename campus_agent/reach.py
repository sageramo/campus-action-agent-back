"""触达：网页关着也能提醒到人（UI .114 起）。

两条路，都不依赖网页开着，也不用装 App：
1. 日历订阅（webcal）：每个账号一个私密订阅地址，系统日历（iOS / macOS / Outlook / Google）订阅后定时拉取，
   截止、突发、课表与已排的落笔块都带闹钟，由手机日历自己在锁屏上响；清单改了，订阅也跟着变。
2. 手机推送（webhook）：截止临近、每天早上的今日安排，推到用户自己的 Server酱（微信）、企业微信群机器人、
   飞书、钉钉或 Bark（iOS）。按地址自动识别格式。

订阅地址里的口令是 HMAC(密钥, 用户id:版本)，不落库；用户点「换一个地址」时版本 +1，旧地址立即失效。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
import secrets
from typing import Any, Callable
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from .time_utils import get_zone

FEED_HORIZON_DAYS = 60
DEFAULT_LEAD_MINUTES = 30
SOON_HOURS = 3
DIGEST_HOUR = 7  # 北京时间 7 点那一轮 cron 发今日安排
WEEKDAY_ICS = ["", "MO", "TU", "WE", "TH", "FR", "SA", "SU"]
XIEYI_SLOTS: dict[str, tuple[str, str, str]] = {
    "chen": ("晨·上午", "06:00", "12:00"),
    "wu": ("午·中午", "12:00", "13:30"),
    "bu": ("晡·下午", "13:30", "18:00"),
    "mu": ("暮·晚间", "18:00", "23:59"),
}
_LEGACY_SLOT_ENDS: dict[tuple[str, str], str] = {
    ("12:00", "14:00"): "wu",
    ("14:00", "18:30"): "bu",
    ("18:30", "23:59"): "mu",
}


# ---- 订阅口令 ------------------------------------------------------------------------------------------
# 本机开发没有配置密钥时，用一个进程内随机值：地址在重启后失效，但绝不会可预测。
_EPHEMERAL_KEY = secrets.token_bytes(32)


def _feed_key() -> bytes:
    raw = os.environ.get("SIXU_FEED_SECRET") or os.environ.get("SIXU_CRON_SECRET") or ""
    if not raw:
        return _EPHEMERAL_KEY
    return hashlib.sha256(("sixu-feed:" + raw).encode("utf-8")).digest()


def feed_token(user_id: str, version: int = 0) -> str:
    sig = hmac.new(_feed_key(), f"{user_id}:{int(version)}".encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return f"{user_id}.{int(version)}.{sig}"


def parse_feed_token(token: str) -> tuple[str, int] | None:
    """Return (user_id, version) when the signature checks out, else None."""
    if not isinstance(token, str) or token.count(".") < 2 or len(token) > 200:
        return None
    user_id, version_text, sig = token.rsplit(".", 2)
    if not user_id or not version_text.isdigit():
        return None
    expected = feed_token(user_id, int(version_text)).rsplit(".", 1)[1]
    if not hmac.compare_digest(sig, expected):
        return None
    return user_id, int(version_text)


# ---- 时间小工具 ----------------------------------------------------------------------------------------
def _ms(value: object) -> int | None:
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=get_zone())
    return int(dt.timestamp() * 1000)


def _stamp(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _bj(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=get_zone())


def _bj_stamp(date_str: str, hhmm: str) -> str:
    if hhmm == "24:00":
        nxt = datetime.fromisoformat(date_str) + timedelta(days=1)
        return nxt.strftime("%Y%m%dT000000")
    return f"{date_str.replace('-', '')}T{hhmm.replace(':', '')}00"


def _escape(value: object) -> str:
    text = str(value)
    return text.replace("\\", "\\\\").replace("\r\n", "\\n").replace("\n", "\\n").replace(",", "\\,").replace(";", "\\;")


def _fold(line: str) -> str:
    """RFC 5545: fold at 75 octets (Chinese is 3 octets a character)."""
    parts: list[str] = []
    current = ""
    size = 0
    for ch in line:
        n = len(ch.encode("utf-8"))
        if size + n > (74 if parts else 75):
            parts.append(current)
            current, size = "", 0
        current += ch
        size += n
    parts.append(current)
    return "\r\n ".join(parts)


def _active(item: dict[str, Any]) -> bool:
    return item.get("status") in (None, "active")


def _is_personal_task(task: dict[str, Any]) -> bool:
    notes = task.get("notes")
    return isinstance(notes, list) and "个人任务" in notes


def _infer_dianmo_slot(task: dict[str, Any], xieyi_slots: dict[str, Any]) -> str | None:
    tid = str(task.get("id") or "")
    if tid and tid in xieyi_slots and str(xieyi_slots[tid]) in XIEYI_SLOTS:
        return str(xieyi_slots[tid])
    s_ms = _ms(task.get("earliest_start_at"))
    e_ms = _ms(task.get("deadline_at"))
    if s_ms is None or e_ms is None:
        return None
    s_bj = _bj(s_ms)
    e_bj = _bj(e_ms)
    if s_bj.date() != e_bj.date():
        return None
    pair = (s_bj.strftime("%H:%M"), e_bj.strftime("%H:%M"))
    for key, (_label, st, en) in XIEYI_SLOTS.items():
        if pair == (st, en):
            return key
    return _LEGACY_SLOT_ENDS.get(pair)


# ---- 要提醒的时刻（覆盖时序山水与手札烟水「点墨」）---------------------------------------------------
def reminder_targets(snapshot: dict[str, Any] | None, now_ms: int, *, xieyi: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    snap = snapshot if isinstance(snapshot, dict) else {}
    x_obj = xieyi if isinstance(xieyi, dict) else {}
    x_slots = x_obj.get("slots") if isinstance(x_obj.get("slots"), dict) else {}
    targets: list[dict[str, Any]] = []
    existing_task_ids: set[str] = set()
    for task in snap.get("tasks") or []:
        if not isinstance(task, dict) or not _active(task):
            continue
        tid = str(task.get("id") or "task")
        existing_task_ids.add(tid)
        slot = _infer_dianmo_slot(task, x_slots)
        at = _ms(task.get("deadline_at"))
        if at is None:
            earliest = task.get("earliest_start_at")
            if isinstance(earliest, str) and len(earliest) >= 10:
                end_hm = XIEYI_SLOTS[slot][2] if slot in XIEYI_SLOTS else "23:59"
                at = _ms(f"{earliest[:10]}T{end_hm}:00+08:00")
        if at is not None and at > now_ms:
            is_dianmo = _is_personal_task(task) and task.get("estimate_minutes") is None
            entry: dict[str, Any] = {
                "id": tid,
                "kind": "dianmo" if is_dianmo else "deadline",
                "title": task.get("title") or "未命名的事",
                "at": at,
                "end": None,
                "location": task.get("location"),
            }
            if is_dianmo and slot:
                entry["slot"] = slot
            targets.append(entry)
    for event in snap.get("events") or []:
        if not isinstance(event, dict) or not _active(event):
            continue
        at = _ms(event.get("start_at"))
        if at is not None and at > now_ms:
            kind = "appointment" if event.get("kind") == "appointment" else "event"
            targets.append({"id": str(event.get("id") or "event"), "kind": kind, "title": event.get("title") or "未命名的事", "at": at, "end": _ms(event.get("end_at")), "location": event.get("location")})
    for note in x_obj.get("notes") or []:
        if not isinstance(note, dict) or note.get("done"):
            continue
        promoted = str(note.get("promotedTaskId") or "")
        if promoted and promoted in existing_task_ids:
            continue
        date_s = str(note.get("date") or "").strip()
        slot_k = str(note.get("slot") or "").strip()
        title_s = str(note.get("title") or "").strip()
        if not title_s or len(date_s) != 10 or slot_k not in XIEYI_SLOTS:
            continue
        at = _ms(f"{date_s}T{XIEYI_SLOTS[slot_k][2]}:00+08:00")
        if at is not None and at > now_ms:
            targets.append({
                "id": str(note.get("id") or f"xn-{date_s}-{slot_k}"),
                "kind": "dianmo",
                "title": title_s,
                "at": at,
                "end": None,
                "location": None,
                "slot": slot_k,
            })
    targets.sort(key=lambda t: t["at"])
    return targets


def _first_routine_date(routine: dict[str, Any]) -> str | None:
    start = routine.get("from")
    days = routine.get("weekdays")
    if not isinstance(start, str) or not isinstance(days, list) or not days:
        return None
    try:
        day0 = datetime.fromisoformat(start[:10]).date()
    except ValueError:
        return None
    want = {int(d) for d in days if isinstance(d, int) or (isinstance(d, str) and d.isdigit())}
    for offset in range(7):
        day = day0 + timedelta(days=offset)
        if day.isoweekday() in want:
            iso = day.isoformat()
            if isinstance(routine.get("until"), str) and iso > routine["until"]:
                return None
            return iso
    return None


def _work_blocks(snapshot: dict[str, Any], now_ms: int) -> list[dict[str, Any]]:
    """已排好的落笔块：用和画卷同一个排程引擎现算，失败就不带（订阅照样有截止与课表）。"""
    try:
        from .layers import calendar_snapshot

        now_iso = _bj(now_ms).replace(microsecond=0).isoformat()
        result = calendar_snapshot({"snapshot": snapshot, "now": now_iso})
    except Exception:
        return []
    blocks = []
    for block in (result.get("layers") or {}).get("work") or []:
        s, e = _ms(block.get("start")), _ms(block.get("end"))
        if s is not None and e is not None and e > s and e > now_ms:
            blocks.append({**block, "_s": s, "_e": e})
    return blocks


def ics_feed(snapshot: dict[str, Any] | None, *, now_ms: int, lead: int = DEFAULT_LEAD_MINUTES, name: str = "司序", xieyi: dict[str, Any] | None = None) -> tuple[str, dict[str, int]]:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Sixu Marshal//知所先后//ZH",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_escape(name)}",
        "X-WR-TIMEZONE:Asia/Shanghai",
        "REFRESH-INTERVAL;VALUE=DURATION:PT1H",
        "X-PUBLISHED-TTL:PT1H",
        "BEGIN:VTIMEZONE",
        "TZID:Asia/Shanghai",
        "BEGIN:STANDARD",
        "TZOFFSETFROM:+0800",
        "TZOFFSETTO:+0800",
        "TZNAME:CST",
        "DTSTART:19700101T000000",
        "END:STANDARD",
        "END:VTIMEZONE",
    ]
    snap = snapshot if isinstance(snapshot, dict) else {}
    horizon = now_ms + FEED_HORIZON_DAYS * 86400000
    counts = {"deadlines": 0, "events": 0, "routines": 0, "work": 0}
    for t in reminder_targets(snap, now_ms, xieyi=xieyi):
        if t["at"] > horizon:
            continue
        deadline = t["kind"] in ("deadline", "dianmo")
        counts["deadlines" if deadline else "events"] += 1
        end = t["at"] if deadline else (t["end"] or t["at"] + 3600000)
        start = t["at"] - 15 * 60000 if deadline else t["at"]
        if t["kind"] == "dianmo":
            summary = f"点墨｜{t['title']}"
        elif t["kind"] == "deadline":
            summary = f"截止｜{t['title']}"
        else:
            summary = f"{'约定' if t['kind'] == 'appointment' else '突发'}｜{t['title']}"
        lines += ["BEGIN:VEVENT", f"UID:{t['id']}-{t['at']}@sixu.marshal", f"DTSTAMP:{_stamp(now_ms)}", f"DTSTART:{_stamp(start)}", f"DTEND:{_stamp(end)}", f"SUMMARY:{_escape(summary)}"]
        if t.get("location"):
            lines.append(f"LOCATION:{_escape(t['location'])}")
        trigger = f"TRIGGER;RELATED=END:-PT{lead}M" if deadline else f"TRIGGER:-PT{lead}M"
        lines += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_escape(t['title'] + (' · 截止' if deadline else ' · 开始') + f'前{lead}分钟')}", trigger, "END:VALARM", "END:VEVENT"]
    for routine in snap.get("routines") or []:
        if not isinstance(routine, dict) or not routine.get("start") or not routine.get("end"):
            continue
        first = _first_routine_date(routine)
        if not first:
            continue
        by_day = ",".join(WEEKDAY_ICS[d] for d in sorted({int(x) for x in routine.get("weekdays") or [] if str(x).isdigit()}) if 0 < d < 8)
        if not by_day:
            continue
        counts["routines"] += 1
        rrule = f"RRULE:FREQ=WEEKLY;INTERVAL={2 if routine.get('week_interval') == 2 else 1};BYDAY={by_day};WKST=MO"
        if isinstance(routine.get("until"), str):
            until = _ms(f"{routine['until'][:10]}T23:59:59+08:00")
            if until:
                rrule += f";UNTIL={_stamp(until)}"
        lines += ["BEGIN:VEVENT", f"UID:routine-{routine.get('id', 'r')}@sixu.marshal", f"DTSTAMP:{_stamp(now_ms)}",
                  f"DTSTART;TZID=Asia/Shanghai:{_bj_stamp(first, routine['start'])}", f"DTEND;TZID=Asia/Shanghai:{_bj_stamp(first, routine['end'])}", rrule]
        skips = [d for d in routine.get("skip_dates") or [] if isinstance(d, str) and len(d) == 10]
        if skips:
            lines.append("EXDATE;TZID=Asia/Shanghai:" + ",".join(_bj_stamp(d, routine["start"]) for d in skips))
        lines.append(f"SUMMARY:{_escape('底色｜' + str(routine.get('title') or '例行'))}")
        if routine.get("location"):
            lines.append(f"LOCATION:{_escape(routine['location'])}")
        lines += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_escape(str(routine.get('title') or '例行') + f' · 开始前{lead}分钟')}", f"TRIGGER:-PT{lead}M", "END:VALARM", "END:VEVENT"]
    for block in _work_blocks(snap, now_ms):
        if block["_s"] > horizon:
            continue
        counts["work"] += 1
        title = block.get("title") or "待办事项"
        desc = f"司序已排 · 截止 {str(block['deadline_at'])[:16].replace('T', ' ')}" if block.get("deadline_at") else "司序已排"
        lines += ["BEGIN:VEVENT", f"UID:work-{block.get('task_id') or 'task'}-{block['_s']}@sixu.marshal", f"DTSTAMP:{_stamp(now_ms)}",
                  f"DTSTART:{_stamp(block['_s'])}", f"DTEND:{_stamp(block['_e'])}", f"SUMMARY:{_escape('落笔｜' + title)}", f"DESCRIPTION:{_escape(desc)}",
                  "BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_escape(title + f' · 开始前{lead}分钟')}", f"TRIGGER:-PT{lead}M", "END:VALARM", "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(line) for line in lines) + "\r\n", counts


# ---- 推送 ----------------------------------------------------------------------------------------------
def push_kind(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if host.endswith("qyapi.weixin.qq.com"):
        return "wecom"
    if host.endswith("open.feishu.cn") or host.endswith("open.larksuite.com"):
        return "feishu"
    if host.endswith("oapi.dingtalk.com"):
        return "dingtalk"
    if host.endswith("sctapi.ftqq.com") or host.endswith("sc.ftqq.com") or host.endswith(".push.ft07.com"):
        return "serverchan"
    if host == "api.day.app" or "/bark" in urlparse(url).path.lower():
        return "bark"
    return "generic"


PUSH_LABELS = {"wecom": "企业微信群机器人", "feishu": "飞书机器人", "dingtalk": "钉钉机器人", "serverchan": "Server酱（微信）", "bark": "Bark（iOS）", "generic": "通用 Webhook"}


def push_body(url: str, title: str, text: str) -> bytes:
    kind = push_kind(url)
    if kind == "wecom":
        body: dict[str, Any] = {"msgtype": "markdown", "markdown": {"content": f"**{title}**\n{text}"}}
    elif kind == "feishu":
        body = {"msg_type": "text", "content": {"text": f"{title}\n{text}"}}
    elif kind == "dingtalk":
        body = {"msgtype": "text", "text": {"content": f"司序｜{title}\n{text}"}}
    elif kind == "serverchan":
        body = {"title": title[:32], "desp": text}
    elif kind == "bark":
        body = {"title": title, "body": text, "group": "司序"}
    else:
        body = {"title": title, "summary": text, "source": "司序"}
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


Sender = Callable[[str, bytes], None]


def _default_send(url: str, body: bytes) -> None:
    from .proactive import validate_public_url

    checked = validate_public_url(url, verify_dns=True)
    req = Request(checked, data=body, headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "sixu-reach/1"}, method="POST")
    with urlopen(req, timeout=8) as resp:
        raw = resp.read(4096)
    # 企业微信 / 飞书 / 钉钉 / Server酱 的业务错误都以 HTTP 200 + 错误码返回，得看正文。
    try:
        data = json.loads(raw.decode("utf-8") or "{}")
    except ValueError:
        return
    code = data.get("errcode", data.get("code", 0)) if isinstance(data, dict) else 0
    if code not in (0, None, 200, "0"):
        msg = data.get("errmsg") or data.get("msg") or data.get("message") or "推送服务拒绝了这条消息"
        raise ValueError(f"{msg}（{code}）")


def deliver(url: str, title: str, text: str, *, sender: Sender | None = None) -> tuple[bool, str]:
    if not url:
        return False, "还没有设置推送地址"
    try:
        (sender or _default_send)(url, push_body(url, title, text))
        return True, ""
    except Exception as exc:  # network, SSRF guard, provider error
        return False, str(exc)[:160]


def push_settings(profile: dict[str, Any] | None) -> dict[str, Any]:
    push = (profile or {}).get("push_channel") or {}
    subs = [s for s in (push.get("web_push_subscriptions") or []) if isinstance(s, dict) and s.get("endpoint") and isinstance(s.get("keys"), dict)]
    return {
        "webhook_url": push.get("webhook_url") or "",
        "digest": push.get("digest", True) is not False,
        "soon": push.get("soon", True) is not False,
        "feed_version": int(push.get("feed_version") or 0),
        "lead_minutes": int(push.get("lead_minutes") or DEFAULT_LEAD_MINUTES),
        "web_push_subscriptions": subs,
    }


def deliver_web_push_all(
    subs: list[dict[str, Any]],
    title: str,
    body: str,
    *,
    url: str = "./#/calendar",
    tag: str = "sixu-reach",
    sender: Any = None,
) -> dict[str, Any]:
    """Send encrypted Web Push payload to all subscribed devices for one user."""
    from .web_push import send_web_push

    sent = 0
    failed = 0
    gone_endpoints: list[str] = []
    errors: list[str] = []
    payload = {"title": title, "body": body, "url": url, "tag": tag}
    for sub in subs:
        ep = str(sub.get("endpoint") or "")
        ok, status, err = send_web_push(sub, payload, sender=sender)
        if ok:
            sent += 1
        else:
            failed += 1
            if status in (404, 410) and ep:
                gone_endpoints.append(ep)
            if err:
                errors.append(err)
    return {"sent": sent, "failed": failed, "gone_endpoints": gone_endpoints, "errors": errors}


def _hm(ms: int) -> str:
    return _bj(ms).strftime("%H:%M")


def daily_digest(snapshot: dict[str, Any] | None, now_ms: int, *, xieyi: dict[str, Any] | None = None) -> tuple[str, str] | None:
    """今天要做的：时序山水（除底色外：截止、突发/约定、已排落笔块）+ 手札烟水（点墨）+ 明天截止预告。"""
    snap = snapshot if isinstance(snapshot, dict) else {}
    today = _bj(now_ms).date()
    window_start = now_ms - 6 * 3600000
    targets = reminder_targets(snap, window_start, xieyi=xieyi)
    today_shanshui = [t for t in targets if _bj(t["at"]).date() == today and t["kind"] in ("deadline", "event", "appointment")]
    shanshui_task_ids = {t["id"] for t in today_shanshui if t["kind"] == "deadline"}
    today_work = [b for b in _work_blocks(snap, window_start) if _bj(b["_s"]).date() == today and b.get("task_id") not in shanshui_task_ids]
    today_dianmo = [t for t in targets if _bj(t["at"]).date() == today and t["kind"] == "dianmo"]
    tomorrow_dl = [t for t in targets if t["kind"] in ("deadline", "dianmo") and _bj(t["at"]).date() == today + timedelta(days=1)]
    if not today_shanshui and not today_work and not today_dianmo and not tomorrow_dl:
        return None
    lines: list[str] = []
    for t in today_shanshui[:6]:
        verb = "截止" if t["kind"] == "deadline" else "开始"
        lines.append(f"· {_hm(t['at'])} {verb} {t['title']}" + (f"（{t['location']}）" if t.get("location") else ""))
    for b in today_work[:4]:
        lines.append(f"· {_hm(b['_s'])}-{_hm(b['_e'])} 落笔 {b.get('title') or '待办事项'}")
    for t in today_dianmo[:6]:
        slot_k = str(t.get("slot") or "")
        slot_label = XIEYI_SLOTS[slot_k][0] if slot_k in XIEYI_SLOTS else "今日"
        lines.append(f"· {slot_label} 点墨 {t['title']}")
    lines = lines[:10]
    if tomorrow_dl:
        lines.append("明天截止：" + "、".join(t["title"] for t in tomorrow_dl[:5]))
    total_today = len(today_shanshui) + len(today_work) + len(today_dianmo)
    if total_today:
        title = f"今日安排 · {today.month}月{today.day}日 · {total_today} 件"
    else:
        tomorrow = today + timedelta(days=1)
        title = f"明日预告 · {tomorrow.month}月{tomorrow.day}日 · {len(tomorrow_dl)} 件"
    return title, "\n".join(lines)


def soon_items(snapshot: dict[str, Any] | None, now_ms: int, hours: int = SOON_HOURS, *, xieyi: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    snap = snapshot if isinstance(snapshot, dict) else {}
    horizon = now_ms + hours * 3600000
    items = [t for t in reminder_targets(snap, now_ms, xieyi=xieyi) if t["at"] <= horizon]
    covered_task_ids = {t["id"] for t in items if t["kind"] in ("deadline", "dianmo")}
    for block in _work_blocks(snap, now_ms):
        if block["_s"] > now_ms and block["_s"] <= horizon and block.get("task_id") not in covered_task_ids:
            items.append({
                "id": f"work-{block.get('task_id') or 'task'}-{block['_s']}",
                "kind": "work",
                "title": block.get("title") or "待办事项",
                "at": block["_s"],
                "end": block["_e"],
                "location": None,
            })
    items.sort(key=lambda t: t["at"])
    return items


def soon_text(t: dict[str, Any], now_ms: int) -> tuple[str, str]:
    left = max(1, round((t["at"] - now_ms) / 60000))
    left_text = f"{left // 60} 小时 {left % 60} 分" if left >= 60 and left % 60 else (f"{left // 60} 小时" if left >= 60 else f"{left} 分钟")
    kind = t.get("kind")
    if kind == "dianmo":
        slot_k = str(t.get("slot") or "")
        slot_label = XIEYI_SLOTS[slot_k][0] if slot_k in XIEYI_SLOTS else ""
        detail = f"手札烟水（{slot_label}）· {_hm(t['at'])} 截止" if slot_label else f"手札烟水 · {_hm(t['at'])} 截止"
        return f"{t['title']} · 还有 {left_text}截止", detail
    if kind == "work":
        detail = f"{_hm(t['at'])}-{_hm(t['end'])} 已排落笔块" if t.get("end") else f"{_hm(t['at'])} 开始落笔"
        return f"落笔 · {t['title']} · 还有 {left_text}开始", detail
    verb = "截止" if kind == "deadline" else "开始"
    return f"{t['title']} · 还有 {left_text}{verb}", f"{_hm(t['at'])} {verb}" + (f" · {t['location']}" if t.get("location") else "")

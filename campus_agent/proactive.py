"""Proactive campus information sensing, SSRF-safe fetching, deadline radar, and cron scheduler (04/08)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import hashlib
from html.parser import HTMLParser
import ipaddress
import json
import os
import secrets
import socket
import threading
import time
from typing import Any, Callable
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

from .agent_core import generate_weekly_report, normalize_profile, recompute_feedback_metrics
from .auth import get_workspace, load_user_profile_bundle
from .extractor import parse_notice_text
from .governance import (
    collect_dropped_threads,
    compute_interruption_cost,
    detect_dropped_threads,
    evaluate_interruption_gate,
    explain_entry_score,
    mute_keyword,
    normalize_governance,
    pop_audit_item,
    record_filtered_audit,
    record_gate_decision,
    record_trust_outcome,
    set_thread_state,
    set_trust_level,
    trust_status,
    unmute_keyword,
)
from .snapshot import _instant
from .storage import (
    create_subscription_record,
    delete_subscription_record,
    get_inbox_item_by_source_key,
    insert_inbox_item_if_new,
    list_all_users,
    list_inbox_records,
    list_subscriptions_records,
    update_inbox_payload,
    update_inbox_status,
    update_subscription_status,
    upsert_profile_record,
    utc_now_iso,
)
from .time_utils import get_zone
from . import reach

VALID_SUB_KINDS = {"rss", "atom", "html_links", "json_feed"}
MAX_PUSH_ATTEMPTS = 3
_SCHEDULER_LOCK = threading.Lock()
_SCHEDULER_STARTED = False


class _LinkExtractor(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__()
        self.base_url = base_url
        self._href = ""
        self._buf: list[str] = []
        self.links: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            attr_map = dict(attrs)
            href = (attr_map.get("href") or "").strip()
            if href and not href.startswith(("#", "javascript:", "mailto:")):
                self._href = urljoin(self.base_url, href)
                self._buf = []

    def handle_data(self, data: str) -> None:
        if self._href:
            self._buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._href:
            text = " ".join("".join(self._buf).split())
            if len(text) >= 4:
                self.links.append({"title": text[:140], "url": self._href, "summary": "", "published_at": ""})
            self._href = ""
            self._buf = []


def validate_public_url(raw_url: object, *, verify_dns: bool = True) -> str:
    """Strictly allow http(s) URLs pointing only to global public IP space (SSRF guard)."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ValueError("URL 不能为空")
    url = raw_url.strip()
    if len(url) > 500:
        raise ValueError("URL 过长")
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError("只允许 http:// 或 https:// 公开网址")
    if parsed.username or parsed.password:
        raise ValueError("URL 不允许携带账号口令")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in {"localhost", "ip6-localhost"} or host.endswith((".local", ".internal", ".localhost")):
        raise ValueError("出于安全限制，不允许访问本机或内网地址")

    # Reject literal non-global IP immediately (even when offline)
    try:
        ip_obj = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if not ip_obj.is_global:
            raise ValueError("出于安全限制，不允许访问私有或保留网段")
        return url

    if verify_dns or os.environ.get("SIXU_STRICT_DNS") == "1":
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        except socket.gaierror:
            if os.environ.get("SIXU_STRICT_DNS") == "1":
                raise ValueError("无法解析该网址域名") from None
            return url
        for _fam, _kind, _proto, _canon, sockaddr in infos:
            addr = sockaddr[0].split("%")[0]
            try:
                resolved = ipaddress.ip_address(addr)
            except ValueError:
                continue
            if not resolved.is_global:
                raise ValueError("出于安全限制，目标域名解析到了内网或保留地址")
    return url


def _default_fetch(url: str) -> str:
    checked = validate_public_url(url, verify_dns=True)
    req = Request(checked, headers={"User-Agent": "SixuCampusAgent/1.0 (+https://sageramo.github.io/zhinengtijie/)"})
    with urlopen(req, timeout=12) as resp:
        data = resp.read(1_000_000)
    return data.decode("utf-8", errors="replace")


def parse_feed_entries(content: str, kind: str, base_url: str) -> list[dict[str, str]]:
    text = (content or "").strip()
    if not text:
        return []
    entries: list[dict[str, str]] = []
    if kind == "json_feed":
        data = json.loads(text)
        for item in (data.get("items") or [])[:40]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            if title:
                entries.append({
                    "title": title[:140],
                    "url": str(item.get("url") or base_url),
                    "summary": str(item.get("summary") or item.get("content_text") or "")[:300],
                    "published_at": str(item.get("date_published") or "")[:40],
                })
        return entries

    if kind in {"rss", "atom"} or text.lstrip().startswith("<rss") or text.lstrip().startswith("<feed") or text.lstrip().startswith("<?xml"):
        try:
            root = ET.fromstring(text)
            for node in root.findall(".//item")[:40]:
                title = (node.findtext("title") or "").strip()
                if title:
                    entries.append({
                        "title": title[:140],
                        "url": (node.findtext("link") or base_url).strip(),
                        "summary": (node.findtext("description") or "").strip()[:300],
                        "published_at": (node.findtext("pubDate") or "").strip()[:40],
                    })
            if entries:
                return entries
            ns = "{http://www.w3.org/2005/Atom}"
            for node in root.findall(f".//{ns}entry")[:40] + root.findall(".//entry")[:40]:
                title = (node.findtext(f"{ns}title") or node.findtext("title") or "").strip()
                link_el = node.find(f"{ns}link") or node.find("link")
                href = link_el.attrib.get("href", "") if link_el is not None else ""
                if title:
                    entries.append({
                        "title": title[:140],
                        "url": href or base_url,
                        "summary": (node.findtext(f"{ns}summary") or node.findtext("summary") or "").strip()[:300],
                        "published_at": (node.findtext(f"{ns}updated") or node.findtext("updated") or "").strip()[:40],
                    })
            if entries:
                return entries
        except ET.ParseError:
            pass

    parser = _LinkExtractor(base_url)
    parser.feed(text)
    seen: set[str] = set()
    for link in parser.links:
        if link["url"] not in seen:
            seen.add(link["url"])
            entries.append(link)
        if len(entries) >= 30:
            break
    return entries


def list_subscriptions(user: dict[str, Any]) -> list[dict[str, Any]]:
    rows = list_subscriptions_records(user["id"])
    return [
        {
            "id": r["id"],
            "name": r["name"],
            "url": r["url"],
            "kind": r["kind"],
            "keywords": json.loads(r["keywords_json"]),
            "enabled": bool(r["enabled"]),
            "last_checked_at": r["last_checked_at"],
            "last_status": r["last_status"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def create_subscription(user: dict[str, Any], payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("订阅参数必须是 JSON 对象")
    name = str(payload.get("name") or "").strip()[:60]
    url = validate_public_url(payload.get("url"), verify_dns=False)
    kind = str(payload.get("kind") or "rss").strip().lower()
    if kind not in VALID_SUB_KINDS:
        raise ValueError("订阅类型只能是 rss、atom、html_links 或 json_feed")
    if not name:
        name = urlparse(url).hostname or "校园订阅源"
    raw_kw = payload.get("keywords")
    keywords = [str(k).strip()[:30] for k in raw_kw if str(k).strip()] if isinstance(raw_kw, list) else []
    sub_id = f"sub-{secrets.token_hex(6)}"
    row = create_subscription_record(
        sub_id=sub_id,
        user_id=user["id"],
        name=name,
        url=url,
        kind_val=kind,
        keywords_json=json.dumps(keywords[:12], ensure_ascii=False),
        enabled=1,
        now=utc_now_iso(),
    )
    return {
        "id": row["id"],
        "name": row["name"],
        "url": row["url"],
        "kind": row["kind"],
        "keywords": json.loads(row["keywords_json"]),
        "enabled": bool(row["enabled"]),
        "last_checked_at": row["last_checked_at"],
        "last_status": row["last_status"],
        "created_at": row["created_at"],
    }


def delete_subscription(user: dict[str, Any], sub_id: str) -> dict[str, bool]:
    if not delete_subscription_record(user["id"], sub_id):
        raise ValueError("未找到该订阅源")
    return {"ok": True}


def _score_entry(entry: dict[str, str], keywords: list[str], profile: dict[str, Any], xieyi_goals: list[str]) -> tuple[int, list[str]]:
    res = explain_entry_score(entry, keywords, profile, xieyi_goals)
    return res["score"], res["matched"]


def deliver_webhook(url: str, title: str, summary: str) -> bool:
    if not url:
        return False
    try:
        checked = validate_public_url(url, verify_dns=True)
        body = json.dumps({"title": title, "summary": summary, "source": "司序·知己"}, ensure_ascii=False).encode("utf-8")
        req = Request(checked, data=body, headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
        with urlopen(req, timeout=8):
            return True
    except Exception:
        return False


def _save_governance(user_id: str, profile: dict[str, Any], feedback: dict[str, Any], gov: dict[str, Any], now_str: str) -> None:
    profile["governance"] = gov
    upsert_profile_record(
        user_id=user_id,
        profile_json=json.dumps(profile, ensure_ascii=False),
        feedback_json=json.dumps(feedback, ensure_ascii=False),
        now=now_str,
    )


def sense_user_subscriptions(user: dict[str, Any], *, fetcher: Callable[[str], str] | None = None, now_iso: str | None = None) -> dict[str, int]:
    profile, fb, _ = load_user_profile_bundle(user["id"])
    gov = normalize_governance(profile.get("governance"))
    gov_dirty = False
    ws = get_workspace(user)
    snap = ws.get("snapshot") if isinstance(ws.get("snapshot"), dict) else None
    focus = ws.get("focus") if isinstance(ws.get("focus"), dict) else None
    xieyi = ws.get("xieyi") if isinstance(ws.get("xieyi"), dict) else {}
    x_goals = [g.get("title", "") for g in (xieyi.get("goals") or []) if isinstance(g, dict)]
    subs = list_subscriptions(user)
    fetch_fn = fetcher or _default_fetch
    now_str = now_iso or utc_now_iso()
    now_dt = _instant(now_str, "now").astimezone(get_zone())
    now_ms = int(now_dt.timestamp() * 1000)
    today_date = now_dt.date().isoformat()

    checked = 0
    created = 0
    recent_pushes = 0
    webhook = profile.get("push_channel", {}).get("webhook_url") or ""

    for sub in subs:
        if not sub["enabled"]:
            continue
        checked += 1
        try:
            raw = fetch_fn(sub["url"])
            entries = parse_feed_entries(raw, sub["kind"], sub["url"])
            update_subscription_status(sub["id"], checked_at=now_str, status=f"ok:{len(entries)}")
        except Exception as exc:
            update_subscription_status(sub["id"], checked_at=now_str, status=f"error:{str(exc)[:60]}")
            continue

        for entry in entries:
            scored = explain_entry_score(
                entry,
                sub["keywords"],
                profile,
                x_goals,
                muted_keywords=gov["muted_keywords"],
            )
            score = scored["score"]
            matched = scored["matched"]
            if not scored["passed"]:
                gov = record_filtered_audit(
                    gov,
                    entry,
                    sub_name=sub["name"],
                    score=score,
                    reason=scored["filter_reason"],
                    checked_at=now_str,
                )
                gov_dirty = True
                continue
            digest = hashlib.sha256(f"{entry['url']}|{entry['title']}".encode("utf-8")).hexdigest()[:16]
            source_key = f"sub:{sub['id']}:{digest}"
            parsed_notice = parse_notice_text(f"{entry['title']} {entry['summary']}", reference_date=today_date).to_dict()
            time_pts = parsed_notice.get("time_points") or []
            deadline_iso = None
            minutes_left = None
            if time_pts:
                end_v = time_pts[0].get("end_value") or time_pts[0].get("value") or time_pts[0].get("start_value")
                if isinstance(end_v, str) and len(end_v) >= 10:
                    deadline_iso = f"{end_v[:10]}T{end_v[11:16] if len(end_v) >= 16 else '18:00'}:00+08:00"
                    try:
                        dl_ms = int(_instant(deadline_iso, "deadline").timestamp() * 1000)
                        minutes_left = max(0, round((dl_ms - now_ms) / 60000))
                    except ValueError:
                        minutes_left = None
            why = f"命中关键词：{'、'.join(matched)}" if matched else f"来自订阅「{sub['name']}」的校园机会"
            summary = f"{why}。{entry.get('summary') or entry.get('url')}"[:240]
            trust_l2 = gov["trust"]["categories"]["opportunity_capture"]["level"] == 2 and score >= 70
            payload = {
                "url": entry["url"],
                "source_name": sub["name"],
                "matched": matched,
                "score": score,
                "reasons": scored["reasons"] or [why],
                "trust_auto": trust_l2,
                "suggested_task": {
                    "title": entry["title"][:80],
                    "deadline_at": deadline_iso,
                    "estimate_minutes": 60,
                    "location": entry["url"],
                },
            }
            inserted = insert_inbox_item_if_new(
                item_id=f"inb-{secrets.token_hex(6)}",
                user_id=user["id"],
                item_kind="opportunity",
                title=entry["title"][:100],
                summary=summary,
                payload_json=json.dumps(payload, ensure_ascii=False),
                source_key=source_key,
                relevance_score=score,
                now=now_str,
            )
            if inserted:
                created += 1
                gate = evaluate_interruption_gate(
                    {"kind": "opportunity", "title": entry["title"], "score": score, "minutes_left": minutes_left},
                    snapshot=snap,
                    focus=focus,
                    governance=gov,
                    now_ms=now_ms,
                    recent_pushes=recent_pushes,
                )
                gov = record_gate_decision(gov, gate, at_iso=now_str)
                gov_dirty = True
                if webhook and not fetcher and gate["decision"] == "interrupt":
                    if deliver_webhook(webhook, f"司序发现机会：{entry['title']}", summary):
                        recent_pushes += 1
    if gov_dirty:
        _save_governance(user["id"], profile, fb, gov, now_str)
    return {"checked": checked, "created": created}


def scan_user_deadlines(user: dict[str, Any], *, now_iso: str | None = None) -> dict[str, int]:
    ws = get_workspace(user)
    snap = ws.get("snapshot")
    if not isinstance(snap, dict):
        return {"alerts": 0}
    zone = get_zone()
    now_dt = _instant(now_iso, "now").astimezone(zone) if now_iso else datetime.now(zone)
    now_str = now_dt.replace(microsecond=0).isoformat()
    horizon = now_dt + timedelta(hours=48)
    created = 0

    for task in snap.get("tasks") or []:
        if not isinstance(task, dict) or task.get("status") != "active" or not task.get("deadline_at"):
            continue
        try:
            dl = _instant(task["deadline_at"], "deadline_at").astimezone(zone)
        except ValueError:
            continue
        # 已过截止的不再进消息：过了就过了，提醒它只会让信箱堆满做不了的事（.124）
        if now_dt <= dl <= horizon:
            overdue = False
            tag = dl.date().isoformat()
            source_key = f"dl:{task.get('id')}:{tag}"
            title = f"48小时内截止：{task.get('title', '待办')}"
            summary = f"截止时间 {dl.strftime('%m月%d日 %H:%M')}；建议在「日历」或「研墨」中核对当前留白。"
            inserted = insert_inbox_item_if_new(
                item_id=f"inb-{secrets.token_hex(6)}",
                user_id=user["id"],
                item_kind="deadline_alert",
                title=title[:100],
                summary=summary,
                payload_json=json.dumps({"task_id": task.get("id"), "deadline_at": task.get("deadline_at")}, ensure_ascii=False),
                source_key=source_key,
                relevance_score=95 if overdue else 80,
                now=now_str,
            )
            if inserted:
                created += 1
                webhook = reach.push_settings(load_user_profile_bundle(user["id"])[0])["webhook_url"]
                if webhook:
                    reach.deliver(webhook, title[:60], summary, sender=_PUSH_SENDER)
    return {"alerts": created}


# 测试里换成假的发送器；线上为 None，走 reach 的默认发送。
_PUSH_SENDER: Callable[[str, bytes], None] | None = None
_WEB_PUSH_SENDER: Callable[[str, bytes, dict[str, str]], tuple[int, str]] | None = None


def reach_user(user: dict[str, Any], *, now_iso: str | None = None) -> dict[str, int]:
    """每小时一轮：北京时间 7 点那轮推今日安排；任何一轮推 3 小时内要截止或开始的事。经由打断代价门控决定即时推送或静默缓推。"""
    profile, fb, _ = load_user_profile_bundle(user["id"])
    settings = reach.push_settings(profile)
    url = settings["webhook_url"]
    web_subs = list(settings["web_push_subscriptions"])
    if not url and not web_subs:
        return {"pushed": 0, "quiet_deferred": 0}
    gov = normalize_governance(profile.get("governance"))
    gov_dirty = False
    subs_dirty = False
    gone_endpoints: set[str] = set()
    ws = get_workspace(user)
    snap = ws.get("snapshot") if isinstance(ws.get("snapshot"), dict) else None
    focus = ws.get("focus") if isinstance(ws.get("focus"), dict) else None
    xieyi = ws.get("xieyi") if isinstance(ws.get("xieyi"), dict) else None
    zone = get_zone()
    now_dt = _instant(now_iso, "now").astimezone(zone) if now_iso else datetime.now(zone)
    now_ms = int(now_dt.timestamp() * 1000)
    now_str = now_dt.replace(microsecond=0).isoformat()
    pushed = 0
    quiet_deferred = 0

    def _deliver_all(title: str, text: str, *, route: str, tag: str) -> bool:
        nonlocal subs_dirty
        did = False
        if url:
            ok, _ = reach.deliver(url, title, text, sender=_PUSH_SENDER)
            did = did or ok
        active_subs = [s for s in web_subs if s.get("endpoint") not in gone_endpoints]
        if active_subs:
            res = reach.deliver_web_push_all(active_subs, title, text, url=route, tag=tag, sender=_WEB_PUSH_SENDER)
            if res["sent"] > 0:
                did = True
            if res["gone_endpoints"]:
                gone_endpoints.update(res["gone_endpoints"])
                subs_dirty = True
        return did

    def _dispatch_reach_item(
        *,
        source_key: str,
        item_kind: str,
        title: str,
        text: str,
        base_payload: dict[str, Any],
        relevance_score: int,
        gate_item: dict[str, Any],
        route: str,
        tag: str,
    ) -> None:
        nonlocal gov, gov_dirty, pushed, quiet_deferred
        row = get_inbox_item_by_source_key(user["id"], source_key)
        if row is None:
            payload: dict[str, Any] = {**base_payload, "push_delivered_at": None, "push_attempts": 0}
            row = insert_inbox_item_if_new(
                item_id=f"inb-{secrets.token_hex(6)}",
                user_id=user["id"],
                item_kind=item_kind,
                title=title[:100],
                summary=text[:240],
                payload_json=json.dumps(payload, ensure_ascii=False),
                source_key=source_key,
                relevance_score=relevance_score,
                now=now_str,
            )
            if row is None:
                return
        else:
            if row.get("status") != "unread":
                return
            try:
                parsed = json.loads(row.get("payload_json") or "{}")
            except (ValueError, TypeError):
                parsed = {}
            if not isinstance(parsed, dict) or "push_attempts" not in parsed:
                return
            if parsed.get("push_delivered_at"):
                return
            if int(parsed.get("push_attempts") or 0) >= MAX_PUSH_ATTEMPTS:
                return
            payload = dict(parsed)

        gate = evaluate_interruption_gate(
            gate_item,
            snapshot=snap,
            focus=focus,
            governance=gov,
            now_ms=now_ms,
            recent_pushes=pushed,
        )
        gov = record_gate_decision(gov, gate, at_iso=now_str)
        gov_dirty = True
        if gate["decision"] == "interrupt":
            delivered = _deliver_all(title, text, route=route, tag=tag)
            payload["push_attempts"] = int(payload.get("push_attempts") or 0) + 1
            payload["last_push_attempt_at"] = now_str
            if delivered:
                payload["push_delivered_at"] = now_str
                pushed += 1
            update_inbox_payload(user["id"], row["id"], payload_json=json.dumps(payload, ensure_ascii=False))
        else:
            quiet_deferred += 1

    if settings["digest"] and now_dt.hour == reach.DIGEST_HOUR:
        digest = reach.daily_digest(snap, now_ms, xieyi=xieyi)
        if digest:
            title, text = digest
            _dispatch_reach_item(
                source_key=f"digest:{now_dt.date().isoformat()}",
                item_kind="daily_digest",
                title=title,
                text=text,
                base_payload={"text": text},
                relevance_score=70,
                gate_item={"kind": "daily_digest", "title": title},
                route="./#/calendar",
                tag=f"digest-{now_dt.date().isoformat()}",
            )
    if settings["soon"]:
        for t in reach.soon_items(snap, now_ms, xieyi=xieyi):
            title, text = reach.soon_text(t, now_ms)
            mins_left = max(0, round((t["at"] - now_ms) / 60000))
            _dispatch_reach_item(
                source_key=f"soon:{t['id']}:{t['at']}",
                item_kind="reminder",
                title=title,
                text=text,
                base_payload={"target_id": t["id"], "at": t["at"], "kind": t["kind"]},
                relevance_score=90,
                gate_item={"kind": "reminder", "title": title, "minutes_left": mins_left},
                route="./#/calendar",
                tag=f"soon-{t['id']}",
            )
    if subs_dirty:
        push_cfg = dict(profile.get("push_channel") or {})
        push_cfg["web_push_subscriptions"] = [s for s in web_subs if s.get("endpoint") not in gone_endpoints]
        profile["push_channel"] = push_cfg
    if gov_dirty or subs_dirty:
        _save_governance(user["id"], profile, fb, gov, now_str)
    return {"pushed": pushed, "quiet_deferred": quiet_deferred}


def save_weekly_report_to_inbox(user: dict[str, Any], *, now_iso: str | None = None) -> dict[str, Any]:
    profile, _fb, _ = load_user_profile_bundle(user["id"])
    ws = get_workspace(user)
    report = generate_weekly_report(
        {
            "snapshot": ws.get("snapshot"),
            "xieyi": ws.get("xieyi") or {},
            "calibration": ws.get("calibration") or [],
            "now": now_iso,
        },
        profile=profile,
    )
    now_str = now_iso or utc_now_iso()
    source_key = f"weekly:{report['week_start']}"
    inserted = insert_inbox_item_if_new(
        item_id=f"inb-{secrets.token_hex(6)}",
        user_id=user["id"],
        item_kind="weekly_report",
        title=report["title"],
        summary=" · ".join(report["highlights"][:2])[:240],
        payload_json=json.dumps({"markdown": report["markdown"], "highlights": report["highlights"], "next_week_actions": report["next_week_actions"]}, ensure_ascii=False),
        source_key=source_key,
        relevance_score=75,
        now=now_str,
    )
    return {**report, "inbox_saved": bool(inserted)}


def list_inbox(user: dict[str, Any]) -> list[dict[str, Any]]:
    rows = list_inbox_records(user["id"], limit=60)
    return [
        {
            "id": r["id"],
            "kind": r["kind"],
            "title": r["title"],
            "summary": r["summary"],
            "payload": json.loads(r["payload_json"]),
            "relevance_score": int(r["relevance_score"]),
            "status": r["status"],
            "created_at": r["created_at"],
            "resolved_at": r["resolved_at"],
        }
        for r in rows
    ]


def resolve_inbox_item(user: dict[str, Any], item_id: str, action: object) -> dict[str, Any]:
    act = str(action or "").strip().lower()
    if act not in {"accept", "dismiss", "read", "undo"}:
        raise ValueError("action 只能是 accept、dismiss、read 或 undo")
    status = "accepted" if act == "accept" else ("dismissed" if act in {"dismiss", "undo"} else "read")
    now_str = utc_now_iso()
    updated = update_inbox_status(user["id"], item_id, status=status, resolved_at=now_str)
    if not updated:
        raise ValueError("未找到该条主动消息")
    if updated.get("kind") == "opportunity" and act in {"accept", "dismiss", "undo"}:
        profile, fb, _ = load_user_profile_bundle(user["id"])
        gov = normalize_governance(profile.get("governance"))
        outcome = "accept" if act == "accept" else ("undo" if act == "undo" else "reject")
        gov = record_trust_outcome(gov, "opportunity_capture", outcome)
        _save_governance(user["id"], profile, fb, gov, now_str)
    return {
        "id": updated["id"],
        "status": updated["status"],
        "resolved_at": updated["resolved_at"],
        "payload": json.loads(updated["payload_json"]),
    }


def get_governance_overview(user: dict[str, Any], *, now_iso: str | None = None) -> dict[str, Any]:
    profile, _fb, _ = load_user_profile_bundle(user["id"])
    gov = normalize_governance(profile.get("governance"))
    ws = get_workspace(user)
    snap = ws.get("snapshot") if isinstance(ws.get("snapshot"), dict) else None
    focus = ws.get("focus") if isinstance(ws.get("focus"), dict) else None
    xieyi = ws.get("xieyi") if isinstance(ws.get("xieyi"), dict) else None
    zone = get_zone()
    now_dt = _instant(now_iso, "now").astimezone(zone) if now_iso else datetime.now(zone)
    now_ms = int(now_dt.timestamp() * 1000)
    cost = compute_interruption_cost(snap, focus, now_ms)
    collected = collect_dropped_threads(snap, xieyi, list_inbox(user), now_ms, governance=gov)
    return {
        "governance": gov,
        "gate": cost,
        "trust": trust_status(gov),
        "dropped_threads": collected["this_week"],
        "carryover_threads": collected["carryover"],
        "dropped_threads_summary": collected["summary"],
    }


def apply_governance_feedback(user: dict[str, Any], payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("请求体必须是 JSON 对象")
    action = str(payload.get("action") or "").strip().lower()
    profile, fb, _ = load_user_profile_bundle(user["id"])
    gov = normalize_governance(profile.get("governance"))
    now_str = utc_now_iso()

    if action == "set_quiet_mode":
        mode = str(payload.get("mode") or "").strip().lower()
        if mode not in {"strict", "balanced", "open"}:
            raise ValueError("静默模式只能是 strict、balanced 或 open")
        gov["quiet_mode"] = mode
    elif action == "mute":
        gov = mute_keyword(gov, payload.get("keyword"))
    elif action == "unmute":
        gov = unmute_keyword(gov, payload.get("keyword"))
    elif action == "rescue":
        audit_id = str(payload.get("audit_id") or "").strip()
        gov, rescued = pop_audit_item(gov, audit_id)
        if rescued:
            today_date = _instant(now_str, "now").astimezone(get_zone()).date().isoformat()
            parsed_notice = parse_notice_text(rescued["title"], reference_date=today_date).to_dict()
            time_pts = parsed_notice.get("time_points") or []
            deadline_iso = None
            if time_pts:
                end_v = time_pts[0].get("end_value") or time_pts[0].get("value") or time_pts[0].get("start_value")
                if isinstance(end_v, str) and len(end_v) >= 10:
                    deadline_iso = f"{end_v[:10]}T{end_v[11:16] if len(end_v) >= 16 else '18:00'}:00+08:00"
            item_payload = {
                "url": rescued.get("url") or "",
                "source_name": rescued.get("source_name") or "静默审计放行",
                "matched": [],
                "score": max(50, int(rescued.get("score") or 50)),
                "reasons": ["由你在静默过滤审计中手动放行"],
                "suggested_task": {
                    "title": rescued["title"][:80],
                    "deadline_at": deadline_iso,
                    "estimate_minutes": 60,
                    "location": rescued.get("url") or "",
                },
            }
            insert_inbox_item_if_new(
                item_id=f"inb-{secrets.token_hex(6)}",
                user_id=user["id"],
                item_kind="opportunity",
                title=rescued["title"][:100],
                summary=f"手动放行 · 来自「{rescued.get('source_name') or '订阅源'}」"[:240],
                payload_json=json.dumps(item_payload, ensure_ascii=False),
                source_key=f"rescue:{rescued['id']}",
                relevance_score=max(50, int(rescued.get("score") or 50)),
                now=now_str,
            )
    elif action in {"ignore_thread", "snooze_thread", "restore_thread"}:
        days = int(payload.get("days") or 7) if action == "snooze_thread" else 7
        gov = set_thread_state(
            gov,
            str(payload.get("thread_id") or ""),
            action,
            now_iso=payload.get("now") if isinstance(payload.get("now"), str) else now_str,
            days=days,
        )
    else:
        raise ValueError("action 只能是 set_quiet_mode、mute、unmute、rescue、ignore_thread、snooze_thread 或 restore_thread")

    _save_governance(user["id"], profile, fb, gov, now_str)
    return get_governance_overview(user, now_iso=payload.get("now") if isinstance(payload.get("now"), str) else None)


def apply_governance_trust(user: dict[str, Any], payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("请求体必须是 JSON 对象")
    action = str(payload.get("action") or "").strip().lower()
    category = str(payload.get("category") or "").strip()
    profile, fb, _ = load_user_profile_bundle(user["id"])
    gov = normalize_governance(profile.get("governance"))
    if action == "record":
        gov = record_trust_outcome(gov, category, str(payload.get("outcome") or "").strip().lower())
    elif action == "set_level":
        try:
            lvl = int(payload.get("level"))
        except (TypeError, ValueError):
            raise ValueError("level 必须是 1 或 2")
        gov = set_trust_level(gov, category, lvl)
    else:
        raise ValueError("action 只能是 record 或 set_level")
    _save_governance(user["id"], profile, fb, gov, utc_now_iso())
    return {"governance": gov, "trust": trust_status(gov)}


def run_cron_tick(*, job: str = "all", user: dict[str, Any] | None = None, fetcher: Callable[[str], str] | None = None, now_iso: str | None = None) -> dict[str, Any]:
    users = [user] if user is not None else list_all_users()
    if job not in {"all", "sense", "deadlines", "weekly_report", "reach"}:
        raise ValueError("job 只能是 all、sense、deadlines、reach 或 weekly_report")

    def _run_one_user(u: dict[str, Any]) -> tuple[int, int, int, int, int, int]:
        u_subs = 0
        u_opps = 0
        u_alerts = 0
        u_reports = 0
        u_pushes = 0
        try:
            if job in {"all", "sense"}:
                res = sense_user_subscriptions(u, fetcher=fetcher, now_iso=now_iso)
                u_subs += res["checked"]
                u_opps += res["created"]
            if job in {"all", "deadlines"}:
                res = scan_user_deadlines(u, now_iso=now_iso)
                u_alerts += res["alerts"]
            if job in {"all", "reach"}:
                u_pushes += reach_user(u, now_iso=now_iso)["pushed"]
            if job == "weekly_report":
                res = save_weekly_report_to_inbox(u, now_iso=now_iso)
                if res.get("inbox_saved"):
                    u_reports += 1
            return u_subs, u_opps, u_alerts, u_reports, u_pushes, 0
        except Exception as exc:
            print("[cron] user tick error:", u.get("id"), exc)
            return u_subs, u_opps, u_alerts, u_reports, u_pushes, 1

    if len(users) <= 1:
        results = [_run_one_user(u) for u in users]
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(users))) as pool:
            results = list(pool.map(_run_one_user, users))

    subs_checked = sum(r[0] for r in results)
    opportunities = sum(r[1] for r in results)
    alerts = sum(r[2] for r in results)
    reports = sum(r[3] for r in results)
    pushes = sum(r[4] for r in results)
    errors = sum(r[5] for r in results)
    return {
        "ok": True,
        "job": job,
        "users_processed": len(users),
        "subscriptions_checked": subs_checked,
        "opportunities_created": opportunities,
        "deadline_alerts_created": alerts,
        "weekly_reports_created": reports,
        "pushes_sent": pushes,
        "errors": errors,
    }


def start_background_scheduler() -> bool:
    """Opt-in background loop (SIXU_ENABLE_SCHEDULER=1) for always-on hosts."""
    global _SCHEDULER_STARTED
    if os.environ.get("SIXU_ENABLE_SCHEDULER") != "1":
        return False
    with _SCHEDULER_LOCK:
        if _SCHEDULER_STARTED:
            return False
        _SCHEDULER_STARTED = True

    def _loop() -> None:
        last_weekly_week = ""
        while True:
            try:
                now_bj = datetime.now(get_zone())
                run_cron_tick(job="all")
                if now_bj.isoweekday() == 7 and now_bj.hour >= 20:
                    wk_key = now_bj.strftime("%G-W%V")
                    if wk_key != last_weekly_week:
                        run_cron_tick(job="weekly_report")
                        last_weekly_week = wk_key
            except Exception as exc:
                print("[scheduler] tick error:", exc)
            time.sleep(3600)

    threading.Thread(target=_loop, daemon=True, name="sixu-proactive-scheduler").start()
    return True

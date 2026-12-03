"""触达的接口层：订阅地址、推送设置、试发一条、按口令出日历。业务逻辑在 reach.py。"""
from __future__ import annotations

import json
import time
from typing import Any

from . import reach
from . import web_push
from .auth import get_workspace, load_user_profile_bundle
from .storage import get_user_by_id, upsert_profile_record, utc_now_iso


def _mask(url: str) -> str:
    if not url:
        return ""
    return url[:28] + "…" + url[-4:] if len(url) > 40 else url[:12] + "…"


def reach_state(user: dict[str, Any]) -> dict[str, Any]:
    profile, _fb, _ = load_user_profile_bundle(user["id"])
    s = reach.push_settings(profile)
    kind = reach.push_kind(s["webhook_url"]) if s["webhook_url"] else ""
    subs = s["web_push_subscriptions"]
    return {
        "feed_path": f"/api/v3/calendar/feed/{reach.feed_token(user['id'], s['feed_version'])}.ics",
        "push": {"configured": bool(s["webhook_url"]), "kind": kind, "label": reach.PUSH_LABELS.get(kind, ""), "masked_url": _mask(s["webhook_url"])},
        "web_push": {
            "enabled": True,
            "public_key": web_push.vapid_public_key(),
            "count": len(subs),
            "devices": [
                {
                    "endpoint": sub["endpoint"],
                    "hint": _mask(sub["endpoint"]),
                    "label": sub.get("label") or "本机设备",
                    "updated_at": sub.get("updated_at") or "",
                }
                for sub in subs
            ],
        },
        "settings": {"digest": s["digest"], "soon": s["soon"], "lead_minutes": s["lead_minutes"]},
        "digest_hour": reach.DIGEST_HOUR,
    }


def _save_profile(user_id: str, profile: dict[str, Any], feedback: dict[str, Any]) -> None:
    upsert_profile_record(
        user_id=user_id,
        profile_json=json.dumps(profile, ensure_ascii=False),
        feedback_json=json.dumps(feedback, ensure_ascii=False),
        now=utc_now_iso(),
    )


def subscribe_web_push(user: dict[str, Any], payload: object) -> dict[str, Any]:
    clean = web_push.validate_push_subscription(payload)
    profile, feedback, _ = load_user_profile_bundle(user["id"])
    push = dict(profile.get("push_channel") or {})
    subs = [s for s in (push.get("web_push_subscriptions") or []) if isinstance(s, dict) and s.get("endpoint") != clean["endpoint"]]
    subs.append(clean)
    push["web_push_subscriptions"] = subs[-5:]
    profile["push_channel"] = push
    _save_profile(user["id"], profile, feedback)
    return reach_state(user)


def unsubscribe_web_push(user: dict[str, Any], payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("请求必须是 JSON 对象")
    profile, feedback, _ = load_user_profile_bundle(user["id"])
    push = dict(profile.get("push_channel") or {})
    if payload.get("all"):
        push["web_push_subscriptions"] = []
    else:
        target = str(payload.get("endpoint") or "").strip()
        if not target:
            raise ValueError("请提供要移除的订阅 endpoint 或传 all: true")
        push["web_push_subscriptions"] = [
            s for s in (push.get("web_push_subscriptions") or []) if isinstance(s, dict) and s.get("endpoint") != target
        ]
    profile["push_channel"] = push
    _save_profile(user["id"], profile, feedback)
    return reach_state(user)


def update_reach_settings(user: dict[str, Any], payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("设置必须是 JSON 对象")
    profile, feedback, _ = load_user_profile_bundle(user["id"])
    push = dict(profile.get("push_channel") or {})
    if "webhook_url" in payload:
        url = str(payload.get("webhook_url") or "").strip()
        if url:
            from .proactive import validate_public_url

            url = validate_public_url(url, verify_dns=False)
        push["webhook_url"] = url
    for key in ("digest", "soon"):
        if key in payload:
            push[key] = bool(payload[key])
    if "lead_minutes" in payload:
        try:
            lead = int(payload["lead_minutes"])
        except (TypeError, ValueError):
            raise ValueError("lead_minutes 必须是 10、15、30、60 或 120")
        if lead not in (10, 15, 30, 60, 120):
            raise ValueError("lead_minutes 必须是 10、15、30、60 或 120")
        push["lead_minutes"] = lead
    if payload.get("rotate_feed"):
        push["feed_version"] = int(push.get("feed_version") or 0) + 1
    profile["push_channel"] = push
    upsert_profile_record(user_id=user["id"], profile_json=json.dumps(profile, ensure_ascii=False), feedback_json=json.dumps(feedback, ensure_ascii=False), now=utc_now_iso())
    return reach_state(user)


def test_push(user: dict[str, Any], payload: object) -> dict[str, Any]:
    profile, fb, _ = load_user_profile_bundle(user["id"])
    settings = reach.push_settings(profile)
    body = payload if isinstance(payload, dict) else {}
    channel = str(body.get("channel") or "auto").strip().lower()
    url = str(body.get("webhook_url") or "").strip() or settings["webhook_url"]
    subs = settings["web_push_subscriptions"]

    want_web_push = channel == "web_push" or (channel in ("all", "auto") and not url and bool(subs))
    if channel == "all" and subs:
        want_web_push = True

    if want_web_push:
        if not subs:
            raise ValueError("本机或当前账号还没有开启手机锁屏推送")
        res = reach.deliver_web_push_all(
            subs,
            "司序 · 锁屏推送已通",
            "网页关着也能弹出：每日 7:00 早报（时序山水与手札烟水）以及落笔与点墨临近提醒都会直达这里。",
            url="./#/calendar",
            tag="sixu-test",
        )
        if res["gone_endpoints"]:
            gone = set(res["gone_endpoints"])
            push = dict(profile.get("push_channel") or {})
            push["web_push_subscriptions"] = [s for s in subs if s.get("endpoint") not in gone]
            profile["push_channel"] = push
            _save_profile(user["id"], profile, fb)
        if channel == "web_push" or not url:
            ok = res["sent"] > 0
            err = "" if ok else (res["errors"][0] if res["errors"] else "推送服务拒绝了这条消息")
            return {"ok": ok, "error": err, "kind": "web_push", "label": "手机锁屏推送", "sent": res["sent"], "failed": res["failed"]}

    if not url:
        raise ValueError("还没有设置推送地址或开启锁屏推送")
    ok, err = reach.deliver(url, "司序 · 试发一条", "推送通了。截止前、每天早上 7 点的今日安排都会发到这里。")
    return {"ok": ok, "error": err, "kind": reach.push_kind(url), "label": reach.PUSH_LABELS.get(reach.push_kind(url), "")}


def feed_for_token(token: str, *, now_ms: int | None = None) -> str | None:
    parsed = reach.parse_feed_token(token)
    if not parsed:
        return None
    user_id, version = parsed
    user = get_user_by_id(user_id)
    if not user:
        return None
    profile, _fb, _ = load_user_profile_bundle(user_id)
    settings = reach.push_settings(profile)
    if settings["feed_version"] != version:
        return None  # 用户换过地址，旧的作废
    ws = get_workspace(user)
    text, _counts = reach.ics_feed(
        ws.get("snapshot"),
        now_ms=now_ms or int(time.time() * 1000),
        lead=settings["lead_minutes"],
        name="司序 · 日程与截止",
        xieyi=ws.get("xieyi"),
    )
    return text

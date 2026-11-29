"""触达的接口层：订阅地址、推送设置、试发一条、按口令出日历。业务逻辑在 reach.py。"""
from __future__ import annotations

import json
import time
from typing import Any

from . import reach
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
    return {
        "feed_path": f"/api/v3/calendar/feed/{reach.feed_token(user['id'], s['feed_version'])}.ics",
        "push": {"configured": bool(s["webhook_url"]), "kind": kind, "label": reach.PUSH_LABELS.get(kind, ""), "masked_url": _mask(s["webhook_url"])},
        "settings": {"digest": s["digest"], "soon": s["soon"], "lead_minutes": s["lead_minutes"]},
        "digest_hour": reach.DIGEST_HOUR,
    }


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
    profile, _fb, _ = load_user_profile_bundle(user["id"])
    url = ""
    if isinstance(payload, dict) and payload.get("webhook_url"):
        url = str(payload["webhook_url"]).strip()
    url = url or reach.push_settings(profile)["webhook_url"]
    if not url:
        raise ValueError("还没有设置推送地址")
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
    text, _counts = reach.ics_feed(ws.get("snapshot"), now_ms=now_ms or int(time.time() * 1000), lead=settings["lead_minutes"], name="司序 · 日程与截止")
    return text

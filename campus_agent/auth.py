"""User accounts, bearer-token sessions, and optimistic cloud workspace sync."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import re
import secrets
from typing import Any

from .agent_core import default_profile, normalize_profile, recompute_feedback_metrics
from .layers import validate_snapshot_v3
from .storage import (
    compare_and_swap_workspace_record,
    count_unread_inbox,
    create_session_record,
    create_user_record,
    delete_other_sessions,
    delete_session_record,
    get_profile_record,
    get_session_user,
    get_user_by_email,
    get_user_with_password_by_id,
    get_workspace_record,
    update_user_password,
    upsert_profile_record,
    utc_now_iso,
)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
SESSION_DAYS = 30
PBKDF2_ROUNDS = 200_000


class AuthError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "auth_error", details: dict[str, Any] | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.details = details or {}


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt.hex()}${digest.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    try:
        algo, rounds_str, salt_hex, hash_hex = stored.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        rounds = int(rounds_str)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
    except (ValueError, TypeError):
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, rounds)
    return hmac.compare_digest(actual, expected)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _issue_session(user_id: str) -> str:
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    expires = (now + timedelta(days=SESSION_DAYS)).isoformat()
    create_session_record(token_hash=_hash_token(token), user_id=user_id, expires_at=expires, now=now.isoformat())
    return token


def register_user(payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("注册参数必须是对象")
    email = str(payload.get("email") or "").strip().lower()
    password = str(payload.get("password") or "")
    display_name = str(payload.get("display_name") or email.split("@")[0] or "司序学友").strip()[:40]
    if not EMAIL_RE.fullmatch(email) or len(email) > 120:
        raise ValueError("请输入有效的邮箱地址")
    if len(password) < 6 or len(password) > 128:
        raise ValueError("密码长度需在 6 到 128 个字符之间")
    if not display_name:
        display_name = "司序学友"
    if get_user_by_email(email):
        raise AuthError("该邮箱已注册，请直接登录。", 409, "email_exists")

    user_id = f"u-{secrets.token_hex(8)}"
    now = utc_now_iso()
    profile = default_profile()
    feedback = recompute_feedback_metrics(None, {}, [], now)
    user = create_user_record(
        user_id=user_id,
        email=email,
        display_name=display_name,
        password_hash=_hash_password(password),
        profile_json=json.dumps(profile, ensure_ascii=False),
        feedback_json=json.dumps(feedback, ensure_ascii=False),
        now=now,
    )
    token = _issue_session(user_id)
    return {"token": token, "user": user}


def login_user(payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("登录参数必须是对象")
    email = str(payload.get("email") or "").strip().lower()
    password = str(payload.get("password") or "")
    row = get_user_by_email(email)
    if not row or not _verify_password(password, row["password_hash"]):
        raise AuthError("邮箱或密码不正确。", 401, "invalid_credentials")
    token = _issue_session(row["id"])
    user = {k: row[k] for k in ("id", "email", "display_name", "created_at", "updated_at")}
    return {"token": token, "user": user}


def logout_user(auth_header: str | None) -> dict[str, bool]:
    token = extract_bearer_token(auth_header)
    if token:
        delete_session_record(_hash_token(token))
    return {"ok": True}


def change_password(auth_header: str | None, payload: object) -> dict[str, Any]:
    """Verify current password, store new salted hash, and revoke other active sessions."""
    user = require_user(auth_header)
    token = extract_bearer_token(auth_header)
    if not isinstance(payload, dict):
        raise ValueError("修改密码参数必须是对象")
    current_password = str(payload.get("current_password") or "")
    new_password = str(payload.get("new_password") or "")
    if len(new_password) < 6 or len(new_password) > 128:
        raise ValueError("新密码长度需在 6 到 128 个字符之间")
    row = get_user_with_password_by_id(user["id"])
    if not row or not _verify_password(current_password, row["password_hash"]):
        raise AuthError("当前密码不正确。", 401, "invalid_password")
    if new_password == current_password:
        raise ValueError("新密码不能与当前密码相同")
    now = utc_now_iso()
    update_user_password(user["id"], _hash_password(new_password), now)
    delete_other_sessions(user["id"], _hash_token(token) if token else None)
    return {"ok": True, "updated_at": now}


def extract_bearer_token(auth_header: str | None) -> str | None:
    if not isinstance(auth_header, str):
        return None
    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        return None
    return parts[1].strip()


def authenticate_header(auth_header: str | None) -> dict[str, Any] | None:
    token = extract_bearer_token(auth_header)
    if not token:
        return None
    return get_session_user(_hash_token(token), utc_now_iso())


def require_user(auth_header: str | None) -> dict[str, Any]:
    user = authenticate_header(auth_header)
    if not user:
        raise AuthError("请先登录司序账号。", 401, "auth_required")
    return user


def load_user_profile_bundle(user_id: str) -> tuple[dict[str, Any], dict[str, Any], str]:
    rec = get_profile_record(user_id)
    if not rec:
        prof = default_profile()
        fb = recompute_feedback_metrics(None, {}, [], utc_now_iso())
        now = utc_now_iso()
        upsert_profile_record(
            user_id=user_id,
            profile_json=json.dumps(prof, ensure_ascii=False),
            feedback_json=json.dumps(fb, ensure_ascii=False),
            now=now,
        )
        return prof, fb, now
    try:
        prof = normalize_profile(json.loads(rec["profile_json"]))
    except (ValueError, TypeError):
        prof = default_profile()
    try:
        fb = json.loads(rec["feedback_json"])
    except (ValueError, TypeError):
        fb = recompute_feedback_metrics(None, {}, [], utc_now_iso())
    return prof, fb, rec["updated_at"]


def _workspace_from_record(rec: dict[str, Any] | None) -> dict[str, Any]:
    if not rec:
        return {
            "revision": 0,
            "snapshot": None,
            "xieyi": None,
            "focus": None,
            "calibration": None,
            "memory": None,
            "updated_at": None,
        }
    return {
        "revision": int(rec["revision"]),
        "snapshot": json.loads(rec["snapshot_json"]) if rec["snapshot_json"] != "null" else None,
        "xieyi": json.loads(rec["xieyi_json"]),
        "focus": json.loads(rec["focus_json"]),
        "calibration": json.loads(rec["calibration_json"]),
        "memory": json.loads(rec["memory_json"]),
        "updated_at": rec["updated_at"],
    }


def _pick_section(payload: dict[str, Any], key: str, existing_val: Any, expected_type: type, empty_default: Any) -> Any:
    if key in payload and payload[key] is not None:
        val = payload[key]
        return val if isinstance(val, expected_type) else empty_default
    return existing_val if isinstance(existing_val, expected_type) else empty_default


def get_workspace(user: dict[str, Any]) -> dict[str, Any]:
    return _workspace_from_record(get_workspace_record(user["id"]))


def get_me(user: dict[str, Any]) -> dict[str, Any]:
    profile, feedback, _ = load_user_profile_bundle(user["id"])
    ws = get_workspace_record(user["id"])
    return {
        "user": user,
        "profile": profile,
        "feedback": feedback,
        "unread_inbox_count": count_unread_inbox(user["id"]),
        "workspace_revision": int(ws["revision"]) if ws else 0,
    }


def sync_workspace(user: dict[str, Any], payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("同步数据必须是 JSON 对象")
    base_rev = payload.get("base_revision", 0)
    if isinstance(base_rev, bool) or not isinstance(base_rev, int) or base_rev < 0:
        raise ValueError("base_revision 必须是非负整数")
    merge_strategy = str(payload.get("merge_strategy") or "strict")

    existing_ws = _workspace_from_record(get_workspace_record(user["id"]))
    snapshot = payload.get("snapshot") if "snapshot" in payload else existing_ws["snapshot"]
    if snapshot is not None:
        validate_snapshot_v3(snapshot)
    xieyi = _pick_section(payload, "xieyi", existing_ws["xieyi"], dict, {})
    focus = _pick_section(payload, "focus", existing_ws["focus"], dict, {})
    calibration = _pick_section(payload, "calibration", existing_ws["calibration"], list, [])
    memory = _pick_section(payload, "memory", existing_ws["memory"], dict, {})

    now = utc_now_iso()
    ok, new_rev, conflict_row = compare_and_swap_workspace_record(
        user_id=user["id"],
        base_revision=base_rev,
        client_wins=merge_strategy == "client_wins",
        snapshot_json=json.dumps(snapshot, ensure_ascii=False),
        xieyi_json=json.dumps(xieyi, ensure_ascii=False),
        focus_json=json.dumps(focus, ensure_ascii=False),
        calibration_json=json.dumps(calibration, ensure_ascii=False),
        memory_json=json.dumps(memory, ensure_ascii=False),
        now=now,
    )
    if not ok:
        raise AuthError(
            "云端已有更新版本的工作区数据。",
            409,
            "workspace_conflict",
            {"server_workspace": _workspace_from_record(conflict_row)},
        )

    profile, _, _ = load_user_profile_bundle(user["id"])
    feedback = recompute_feedback_metrics(snapshot, xieyi, calibration, now, profile=profile)
    upsert_profile_record(
        user_id=user["id"],
        profile_json=json.dumps(profile, ensure_ascii=False),
        feedback_json=json.dumps(feedback, ensure_ascii=False),
        now=now,
    )
    return {"revision": new_rev, "updated_at": now, "feedback": feedback}


def update_user_profile(user: dict[str, Any], payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("个人档案必须是 JSON 对象")
    raw_profile = payload.get("profile") if isinstance(payload.get("profile"), dict) else payload
    existing_prof = load_user_profile_bundle(user["id"])[0]
    profile = normalize_profile(raw_profile)
    # 推送地址与订阅口令版本只由 /api/v3/reach/settings 改；网页保存画像时带来的 push_channel 一律忽略，免得把它清空。
    profile["push_channel"] = existing_prof.get("push_channel") or profile["push_channel"]
    if "governance" not in raw_profile:
        profile["governance"] = existing_prof.get("governance") or profile["governance"]
    ws = get_workspace(user)
    now = utc_now_iso()
    feedback = recompute_feedback_metrics(ws["snapshot"], ws["xieyi"] or {}, ws["calibration"] or [], now, profile=profile)
    upsert_profile_record(
        user_id=user["id"],
        profile_json=json.dumps(profile, ensure_ascii=False),
        feedback_json=json.dumps(feedback, ensure_ascii=False),
        now=now,
    )
    return {"profile": profile, "feedback": feedback, "updated_at": now}

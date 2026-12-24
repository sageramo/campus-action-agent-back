"""培养方案与修读记录的云端一份：整份存取，带版本号，谁也不能悄悄盖掉谁。

它不并进工作区（workspace.py），有自己的表和版本号。两边共用一个版本号的话，还没换到新版的网页会先把日程
同步到最新，却不认识这一节；等它换上新版，就会拿着最新的版本号，用自己那份直接盖掉别的设备传上来的记录。

合并在网页里做（academic-sync.js）。这里只管三件事：是不是这个账号的，样子对不对，版本对不对得上。
内容不进日志，也不给模型看（steward.py 只读日程）。
"""
from __future__ import annotations

import json
from typing import Any

from .auth import AuthError
from .storage import _connect, _execute, _fetchone, ensure_db, utc_now_iso

SCHEMA = 1
MAX_CHARS = 900_000  # 请求体上限是 1 MiB
LIMITS = {"plans": 20, "attempts": 3000, "substitutions": 1000, "actions": 2000}


def _public(row: dict[str, Any] | None) -> dict[str, Any]:
    if row is None:
        return {"revision": 0, "data": None, "updated_at": None}
    return {"revision": int(row["revision"]), "data": json.loads(row["data_json"]), "updated_at": row["updated_at"]}


def _row(conn: Any, kind: str, user_id: str) -> dict[str, Any] | None:
    return _fetchone(conn, kind, "SELECT * FROM academic_records WHERE user_id = ?", (user_id,))


def get_academic_record(user: dict[str, Any]) -> dict[str, Any]:
    ensure_db()
    with _connect() as (kind, conn):
        return _public(_row(conn, kind, user["id"]))


def _checked(payload: object) -> tuple[int, str]:
    if not isinstance(payload, dict):
        raise ValueError("请求JSON必须是对象")
    base = payload.get("base_revision", 0)
    if isinstance(base, bool) or not isinstance(base, int) or base < 0:
        raise ValueError("base_revision 必须是非负整数")
    data = payload.get("data")
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise ValueError("data 必须是学业数据，schema 为 1")
    kept: dict[str, Any] = {"schema": SCHEMA, "active": data.get("active") if isinstance(data.get("active"), str) else ""}
    for name, most in LIMITS.items():
        items = data.get(name, [])
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ValueError(f"data.{name} 必须是对象的数组")
        if len(items) > most:
            raise ValueError(f"data.{name} 最多 {most} 条")
        kept[name] = items
    text = json.dumps(kept, ensure_ascii=False, separators=(",", ":"))
    if len(text) > MAX_CHARS:
        raise ValueError("培养方案与修读记录太大，账号里存不下")
    return base, text


def save_academic_record(user: dict[str, Any], payload: object) -> dict[str, Any]:
    base, text = _checked(payload)
    now = utc_now_iso()
    ensure_db()
    with _connect() as (kind, conn):
        cur = _execute(
            conn, kind,
            "UPDATE academic_records SET revision = ? + 1, data_json = ?, updated_at = ? WHERE user_id = ? AND revision <= ?",
            (base, text, now, user["id"], base),
        )
        if cur.rowcount != 1:
            cur = _execute(
                conn, kind,
                """INSERT INTO academic_records (user_id, revision, data_json, updated_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(user_id) DO NOTHING""",
                (user["id"], base + 1, text, now),
            )
        if cur.rowcount != 1:
            row = _row(conn, kind, user["id"])
            raise AuthError("账号里的培养方案有更新的一份。", 409, "academic_conflict", {"revision": int(row["revision"]) if row else 0})
    return {"revision": base + 1, "updated_at": now}

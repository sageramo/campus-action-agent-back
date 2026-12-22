"""Six Offices (六司) private records: an end-to-end encrypted, conflict-free sync store.

The browser encrypts every record with a key derived from a passphrase that never leaves the device.
This module therefore only ever sees ``{id, hlc, iv, ct}``: an opaque id (an HMAC of the real one),
a hybrid logical clock, a nonce and ciphertext. Deletions are encrypted tombstones, so even
"something was deleted" is not visible here.

Merging is one rule: for the same id the larger clock wins. That is commutative, associative and
idempotent, so devices may push in any order, any number of times. Each accepted write takes the next
per-user sequence number; ``since`` is a cursor into that sequence.
"""
from __future__ import annotations

import re
import secrets
from typing import Any

from .auth import AuthError
from .storage import _connect, _execute, _fetchall, _fetchone, ensure_db, utc_now_iso

MAX_BATCH = 500
MAX_PAGE = 1000
MAX_RECORDS = 60_000
MAX_CIPHERTEXT = 8_192
MIN_ITERATIONS = 300_000
MAX_ITERATIONS = 5_000_000

_ID = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_HLC = re.compile(r"^[0-9a-z]{9}-[0-9a-z]{4}-[0-9a-z]{1,12}$")
_B64 = re.compile(r"^[A-Za-z0-9+/_-]+={0,2}$")


def _blob(value: object, name: str, *, low: int, high: int) -> str:
    if not isinstance(value, str) or not low <= len(value) <= high or not _B64.fullmatch(value):
        raise ValueError(f"{name}格式不正确")
    return value


def _vault(conn: Any, kind: str, user_id: str) -> dict[str, Any] | None:
    return _fetchone(conn, kind, "SELECT * FROM life_vaults WHERE user_id = ?", (user_id,))


def _public(row: dict[str, Any] | None, count: int) -> dict[str, Any]:
    if row is None:
        return {"exists": False}
    return {
        "exists": True,
        "epoch": row["epoch"],
        "salt": row["salt"],
        "iterations": int(row["iterations"]),
        "check": {"iv": row["check_iv"], "ct": row["check_ct"]},
        "seq": int(row["seq"]),
        "count": count,
        "created_at": row["created_at"],
    }


def _count(conn: Any, kind: str, user_id: str) -> int:
    row = _fetchone(conn, kind, "SELECT COUNT(*) AS n FROM life_records WHERE user_id = ?", (user_id,))
    return int(row["n"]) if row else 0


def vault_state(user: dict[str, Any]) -> dict[str, Any]:
    ensure_db()
    with _connect() as (kind, conn):
        return _public(_vault(conn, kind, user["id"]), _count(conn, kind, user["id"]))


def change_vault(user: dict[str, Any], payload: object) -> dict[str, Any]:
    """``create`` a vault, or ``reset`` it: wipe every ciphertext and start again under a new passphrase."""
    if not isinstance(payload, dict):
        raise ValueError("请求JSON必须是对象")
    action = payload.get("action")
    if action not in {"create", "reset", "delete"}:
        raise ValueError("action 只能是 create、reset 或 delete")
    if action in {"reset", "delete"} and payload.get("confirm") is not True:
        raise ValueError("清空云端密文需要明确确认")
    ensure_db()
    user_id = user["id"]
    if action == "delete":
        with _connect() as (kind, conn):
            _execute(conn, kind, "DELETE FROM life_records WHERE user_id = ?", (user_id,))
            _execute(conn, kind, "DELETE FROM life_vaults WHERE user_id = ?", (user_id,))
        return {"exists": False}
    salt = _blob(payload.get("salt"), "盐", low=16, high=88)
    check = payload.get("check")
    if not isinstance(check, dict):
        raise ValueError("缺少口令校验块")
    check_iv = _blob(check.get("iv"), "校验块", low=12, high=32)
    check_ct = _blob(check.get("ct"), "校验块", low=16, high=256)
    iterations = payload.get("iterations")
    if isinstance(iterations, bool) or not isinstance(iterations, int) or not MIN_ITERATIONS <= iterations <= MAX_ITERATIONS:
        raise ValueError("派生轮数超出允许范围")
    now = utc_now_iso()
    epoch = secrets.token_hex(8)
    with _connect() as (kind, conn):
        if action == "reset":
            _execute(conn, kind, "DELETE FROM life_records WHERE user_id = ?", (user_id,))
            _execute(conn, kind, "DELETE FROM life_vaults WHERE user_id = ?", (user_id,))
        inserted = _execute(
            conn, kind,
            """INSERT INTO life_vaults (user_id, epoch, salt, iterations, check_iv, check_ct, seq, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?) ON CONFLICT(user_id) DO NOTHING""",
            (user_id, epoch, salt, iterations, check_iv, check_ct, now, now),
        )
        if inserted.rowcount != 1:
            raise AuthError("云端已经有一方印了，请用原来的口令打开。", 409, "vault_exists")
        return _public(_vault(conn, kind, user_id), 0)


def _clean(raw: object) -> tuple[str, str, str, str]:
    if not isinstance(raw, dict):
        raise ValueError("记录必须是对象")
    record_id, hlc = raw.get("id"), raw.get("hlc")
    if not isinstance(record_id, str) or not _ID.fullmatch(record_id):
        raise ValueError("记录编号格式不正确")
    if not isinstance(hlc, str) or not _HLC.fullmatch(hlc):
        raise ValueError("记录时刻格式不正确")
    return record_id, hlc, _blob(raw.get("iv"), "随机数", low=12, high=32), _blob(raw.get("ct"), "密文", low=16, high=MAX_CIPHERTEXT)


def sync_life(user: dict[str, Any], payload: object) -> dict[str, Any]:
    """Push a batch and pull everything after ``since``. Safe to repeat."""
    if not isinstance(payload, dict):
        raise ValueError("请求JSON必须是对象")
    since = payload.get("since", 0)
    if isinstance(since, bool) or not isinstance(since, int) or since < 0:
        raise ValueError("since 必须是非负整数")
    incoming = payload.get("records", [])
    if not isinstance(incoming, list) or len(incoming) > MAX_BATCH:
        raise ValueError(f"一次最多上传 {MAX_BATCH} 条")
    records = [_clean(raw) for raw in incoming]
    ensure_db()
    user_id = user["id"]
    accepted = 0
    with _connect() as (kind, conn):
        vault = _vault(conn, kind, user_id)
        if vault is None:
            raise AuthError("云端还没有印，请先设口令。", 409, "vault_missing")
        if payload.get("epoch") != vault["epoch"]:
            raise AuthError("云端的印换过了，请重新输入口令。", 409, "vault_changed")
        if records:
            # The row lock taken here serialises concurrent pushes, so sequence numbers never interleave.
            _execute(conn, kind, "UPDATE life_vaults SET seq = seq + ?, updated_at = ? WHERE user_id = ?", (len(records), utc_now_iso(), user_id))
            vault = _vault(conn, kind, user_id)
            if vault is None or vault["epoch"] != payload.get("epoch"):
                raise AuthError("云端的印换过了，请重新输入口令。", 409, "vault_changed")
            base = int(vault["seq"]) - len(records)
            # Clocks compare byte by byte; a locale-aware collation could order them differently.
            newer = 'excluded.hlc COLLATE "C" > life_records.hlc COLLATE "C"' if kind == "postgres" else "excluded.hlc > life_records.hlc"
            for offset, (record_id, hlc, nonce, ciphertext) in enumerate(records, start=1):
                cur = _execute(
                    conn, kind,
                    f"""INSERT INTO life_records (user_id, id, hlc, iv, ct, seq) VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(user_id, id) DO UPDATE SET hlc = excluded.hlc, iv = excluded.iv, ct = excluded.ct, seq = excluded.seq
                        WHERE {newer}""",
                    (user_id, record_id, hlc, nonce, ciphertext, base + offset),
                )
                accepted += max(0, cur.rowcount)
            if _count(conn, kind, user_id) > MAX_RECORDS:
                raise ValueError("云端的记录太多了，请先导出备份并清理")
        rows = _fetchall(
            conn, kind,
            "SELECT id, hlc, iv, ct, seq FROM life_records WHERE user_id = ? AND seq > ? ORDER BY seq LIMIT ?",
            (user_id, since, MAX_PAGE + 1),
        )
        more = len(rows) > MAX_PAGE
        rows = rows[:MAX_PAGE]
        # Rows committed after ``vault`` was read are simply returned again next time; merging is idempotent.
        cursor = int(rows[-1]["seq"]) if rows and more else max(int(vault["seq"]), int(rows[-1]["seq"]) if rows else 0)
        return {
            "epoch": vault["epoch"],
            "seq": cursor,
            "more": more,
            "accepted": accepted,
            "records": [{"id": row["id"], "hlc": row["hlc"], "iv": row["iv"], "ct": row["ct"]} for row in rows],
        }

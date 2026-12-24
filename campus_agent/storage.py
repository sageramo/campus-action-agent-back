"""Dual-backend relational persistence for 司序 (SQLite locally, PostgreSQL via DATABASE_URL in cloud).

Never stores model keys; isolates each user's workspace, profile, subscriptions, and proactive inbox.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
from queue import Empty, Full, LifoQueue
import sqlite3
import threading
import time
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = ROOT / "data" / "sixu_cloud.db"

_DB_LOCK = threading.RLock()
_INITIALIZED_TARGET: str | None = None
_TEST_DB_PATH: str | None = None
_PG_POOL_LOCK = threading.Lock()
_PG_POOL_STATE: dict[str, Any] = {"target": None, "max": 0, "sem": None, "idle": None}


def _pg_pool_max() -> int:
    try:
        val = int(os.environ.get("SIXU_PG_POOL_MAX", "12"))
    except ValueError:
        val = 12
    return max(2, min(32, val))


def _pg_idle_ttl() -> float:
    try:
        val = float(os.environ.get("SIXU_PG_IDLE_TTL", "240"))
    except ValueError:
        val = 240.0
    return max(30.0, min(1800.0, val))


def _get_pg_pool(target: str) -> tuple[threading.BoundedSemaphore, LifoQueue]:
    want_max = _pg_pool_max()
    with _PG_POOL_LOCK:
        if _PG_POOL_STATE["target"] != target or _PG_POOL_STATE["max"] != want_max or _PG_POOL_STATE["sem"] is None:
            old_idle = _PG_POOL_STATE.get("idle")
            if old_idle is not None:
                while True:
                    try:
                        entry = old_idle.get_nowait()
                        c = entry[0] if isinstance(entry, tuple) else entry
                        c.close()
                    except Empty:
                        break
                    except Exception:
                        pass
            _PG_POOL_STATE["target"] = target
            _PG_POOL_STATE["max"] = want_max
            _PG_POOL_STATE["sem"] = threading.BoundedSemaphore(want_max)
            _PG_POOL_STATE["idle"] = LifoQueue(maxsize=want_max)
        return _PG_POOL_STATE["sem"], _PG_POOL_STATE["idle"]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _db_target() -> tuple[str, str]:
    if _TEST_DB_PATH is not None:
        return ("sqlite", _TEST_DB_PATH)
    url = os.environ.get("DATABASE_URL", "").strip()
    if url.startswith(("postgres://", "postgresql://")):
        return ("postgres", url)
    path = os.environ.get("SIXU_DB_PATH", "").strip() or str(DEFAULT_DB_PATH)
    return ("sqlite", path)


def reset_db_for_tests(db_path: str | Path | None = None) -> None:
    """Point storage at an isolated SQLite database for automated tests and initialize schema."""
    global _INITIALIZED_TARGET, _TEST_DB_PATH
    with _DB_LOCK:
        _INITIALIZED_TARGET = None
        _TEST_DB_PATH = str(db_path) if db_path is not None else None
        init_db()


@contextmanager
def _connect() -> Iterator[tuple[str, Any]]:
    kind, target = _db_target()
    if kind == "postgres":
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise RuntimeError("使用 PostgreSQL DATABASE_URL 需要安装 psycopg[binary]") from exc
        sem, idle = _get_pg_pool(target)
        ttl = _pg_idle_ttl()
        if not sem.acquire(timeout=15):
            raise RuntimeError("数据库连接繁忙，请稍后再试")
        conn = None
        try:
            now_mono = time.monotonic()
            while True:
                try:
                    entry = idle.get_nowait()
                except Empty:
                    break
                candidate, returned_at = entry if isinstance(entry, tuple) else (entry, now_mono)
                if getattr(candidate, "closed", False) or (now_mono - returned_at) > ttl:
                    try:
                        candidate.close()
                    except Exception:
                        pass
                    continue
                conn = candidate
                break
            if conn is None:
                conn = psycopg.connect(
                    target,
                    row_factory=dict_row,
                    connect_timeout=10,
                    keepalives=1,
                    keepalives_idle=60,
                    keepalives_interval=15,
                    keepalives_count=4,
                )
            yield kind, conn
            conn.commit()
            try:
                idle.put_nowait((conn, time.monotonic()))
                conn = None
            except Full:
                pass
        except Exception:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
                try:
                    conn.close()
                except Exception:
                    pass
                conn = None
            raise
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            sem.release()
        return

    with _DB_LOCK:
        db_file = Path(target)
        db_file.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_file), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield kind, conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _sql(kind: str, query: str) -> str:
    return query.replace("?", "%s") if kind == "postgres" else query


def _execute(conn: Any, kind: str, query: str, params: tuple[Any, ...] = ()) -> Any:
    cur = conn.cursor()
    cur.execute(_sql(kind, query), params)
    return cur


def _fetchone(conn: Any, kind: str, query: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    row = _execute(conn, kind, query, params).fetchone()
    return dict(row) if row is not None else None


def _fetchall(conn: Any, kind: str, query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    rows = _execute(conn, kind, query, params).fetchall()
    return [dict(r) for r in rows]


_SCHEMA_STATEMENTS = [
    """CREATE TABLE IF NOT EXISTS users (
        id TEXT PRIMARY KEY,
        email TEXT NOT NULL UNIQUE,
        display_name TEXT NOT NULL,
        password_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS workspaces (
        user_id TEXT PRIMARY KEY,
        revision INTEGER NOT NULL DEFAULT 0,
        snapshot_json TEXT NOT NULL,
        xieyi_json TEXT NOT NULL,
        focus_json TEXT NOT NULL,
        calibration_json TEXT NOT NULL,
        memory_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS user_profiles (
        user_id TEXT PRIMARY KEY,
        profile_json TEXT NOT NULL,
        feedback_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS app_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS subscriptions (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        name TEXT NOT NULL,
        url TEXT NOT NULL,
        kind TEXT NOT NULL,
        keywords_json TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        last_checked_at TEXT,
        last_status TEXT,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS inbox_items (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        title TEXT NOT NULL,
        summary TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        source_key TEXT NOT NULL,
        relevance_score INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'unread',
        created_at TEXT NOT NULL,
        resolved_at TEXT
    )""",
    # 培养方案与修读记录：整份一行，版本号自成一套，不和工作区共用（见 academic_record.py）。
    """CREATE TABLE IF NOT EXISTS academic_records (
        user_id TEXT PRIMARY KEY,
        revision INTEGER NOT NULL,
        data_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    # 六司：每条记录在用户设备上加密，这里只有密文与逻辑时钟（见 life_vault.py）。
    """CREATE TABLE IF NOT EXISTS life_vaults (
        user_id TEXT PRIMARY KEY,
        epoch TEXT NOT NULL,
        salt TEXT NOT NULL,
        iterations INTEGER NOT NULL,
        check_iv TEXT NOT NULL,
        check_ct TEXT NOT NULL,
        seq BIGINT NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS life_records (
        user_id TEXT NOT NULL,
        id TEXT NOT NULL,
        hlc TEXT NOT NULL,
        iv TEXT NOT NULL,
        ct TEXT NOT NULL,
        seq BIGINT NOT NULL,
        PRIMARY KEY (user_id, id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_life_user_seq ON life_records (user_id, seq)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_inbox_user_source ON inbox_items (user_id, source_key)",
    "CREATE INDEX IF NOT EXISTS idx_inbox_user_status ON inbox_items (user_id, status, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_subs_user ON subscriptions (user_id, enabled)",
    "CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions (user_id)",
]


def init_db() -> None:
    global _INITIALIZED_TARGET
    kind, target = _db_target()
    tag = f"{kind}:{target}"
    with _DB_LOCK:
        if _INITIALIZED_TARGET == tag:
            return
        with _connect() as (c_kind, conn):
            for stmt in _SCHEMA_STATEMENTS:
                _execute(conn, c_kind, stmt)
        _INITIALIZED_TARGET = tag


def ensure_db() -> None:
    if _INITIALIZED_TARGET != f"{_db_target()[0]}:{_db_target()[1]}":
        init_db()


def storage_status() -> dict[str, Any]:
    kind, _target = _db_target()
    status: dict[str, Any] = {"backend": kind, "persistent_cloud": kind == "postgres"}
    if kind == "postgres":
        status["pool_max"] = _pg_pool_max()
    return status


def create_user_record(*, user_id: str, email: str, display_name: str, password_hash: str, profile_json: str, feedback_json: str, now: str) -> dict[str, Any]:
    ensure_db()
    with _connect() as (kind, conn):
        _execute(
            conn, kind,
            "INSERT INTO users (id, email, display_name, password_hash, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, email, display_name, password_hash, now, now),
        )
        _execute(
            conn, kind,
            "INSERT INTO user_profiles (user_id, profile_json, feedback_json, updated_at) VALUES (?, ?, ?, ?)",
            (user_id, profile_json, feedback_json, now),
        )
    return {"id": user_id, "email": email, "display_name": display_name, "created_at": now, "updated_at": now}


def get_user_by_email(email: str) -> dict[str, Any] | None:
    ensure_db()
    with _connect() as (kind, conn):
        return _fetchone(conn, kind, "SELECT * FROM users WHERE email = ?", (email,))


def get_user_by_id(user_id: str) -> dict[str, Any] | None:
    ensure_db()
    with _connect() as (kind, conn):
        return _fetchone(conn, kind, "SELECT id, email, display_name, created_at, updated_at FROM users WHERE id = ?", (user_id,))


def get_user_with_password_by_id(user_id: str) -> dict[str, Any] | None:
    ensure_db()
    with _connect() as (kind, conn):
        return _fetchone(conn, kind, "SELECT * FROM users WHERE id = ?", (user_id,))


def update_user_password(user_id: str, password_hash: str, now: str) -> bool:
    ensure_db()
    with _connect() as (kind, conn):
        cur = _execute(conn, kind, "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?", (password_hash, now, user_id))
        return cur.rowcount > 0


def list_all_users() -> list[dict[str, Any]]:
    ensure_db()
    with _connect() as (kind, conn):
        return _fetchall(conn, kind, "SELECT id, email, display_name, created_at, updated_at FROM users ORDER BY created_at ASC")


def create_session_record(*, token_hash: str, user_id: str, expires_at: str, now: str) -> None:
    ensure_db()
    with _connect() as (kind, conn):
        _execute(
            conn, kind,
            "INSERT INTO sessions (token_hash, user_id, expires_at, created_at) VALUES (?, ?, ?, ?)",
            (token_hash, user_id, expires_at, now),
        )


def get_session_user(token_hash: str, now: str) -> dict[str, Any] | None:
    ensure_db()
    with _connect() as (kind, conn):
        row = _fetchone(
            conn, kind,
            """SELECT u.id, u.email, u.display_name, u.created_at, u.updated_at, s.expires_at
               FROM sessions s JOIN users u ON s.user_id = u.id
               WHERE s.token_hash = ?""",
            (token_hash,),
        )
        if not row:
            return None
        if row["expires_at"] <= now:
            _execute(conn, kind, "DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
            return None
        return {k: row[k] for k in ("id", "email", "display_name", "created_at", "updated_at")}


def delete_session_record(token_hash: str) -> None:
    ensure_db()
    with _connect() as (kind, conn):
        _execute(conn, kind, "DELETE FROM sessions WHERE token_hash = ?", (token_hash,))


def delete_other_sessions(user_id: str, keep_token_hash: str | None = None) -> None:
    ensure_db()
    with _connect() as (kind, conn):
        if keep_token_hash:
            _execute(conn, kind, "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?", (user_id, keep_token_hash))
        else:
            _execute(conn, kind, "DELETE FROM sessions WHERE user_id = ?", (user_id,))


def get_workspace_record(user_id: str) -> dict[str, Any] | None:
    ensure_db()
    with _connect() as (kind, conn):
        return _fetchone(conn, kind, "SELECT * FROM workspaces WHERE user_id = ?", (user_id,))


def upsert_workspace_record(
    *, user_id: str, revision: int, snapshot_json: str, xieyi_json: str, focus_json: str, calibration_json: str, memory_json: str, now: str
) -> None:
    ensure_db()
    with _connect() as (kind, conn):
        existing = _fetchone(conn, kind, "SELECT user_id FROM workspaces WHERE user_id = ?", (user_id,))
        if existing:
            _execute(
                conn, kind,
                """UPDATE workspaces
                   SET revision = ?, snapshot_json = ?, xieyi_json = ?, focus_json = ?, calibration_json = ?, memory_json = ?, updated_at = ?
                   WHERE user_id = ?""",
                (revision, snapshot_json, xieyi_json, focus_json, calibration_json, memory_json, now, user_id),
            )
        else:
            _execute(
                conn, kind,
                """INSERT INTO workspaces (user_id, revision, snapshot_json, xieyi_json, focus_json, calibration_json, memory_json, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (user_id, revision, snapshot_json, xieyi_json, focus_json, calibration_json, memory_json, now),
            )


def compare_and_swap_workspace_record(
    *,
    user_id: str,
    base_revision: int,
    client_wins: bool,
    snapshot_json: str,
    xieyi_json: str,
    focus_json: str,
    calibration_json: str,
    memory_json: str,
    now: str,
) -> tuple[bool, int, dict[str, Any] | None]:
    """Atomically check revision and write workspace so concurrent saves never silently overwrite."""
    ensure_db()
    with _connect() as (kind, conn):
        if client_wins:
            cur = _execute(
                conn, kind,
                """UPDATE workspaces
                   SET revision = CASE WHEN revision > ? THEN revision + 1 ELSE ? + 1 END,
                       snapshot_json = ?, xieyi_json = ?, focus_json = ?, calibration_json = ?, memory_json = ?, updated_at = ?
                   WHERE user_id = ?""",
                (base_revision, base_revision, snapshot_json, xieyi_json, focus_json, calibration_json, memory_json, now, user_id),
            )
            if cur.rowcount == 0:
                ins = _execute(
                    conn, kind,
                    """INSERT INTO workspaces (user_id, revision, snapshot_json, xieyi_json, focus_json, calibration_json, memory_json, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(user_id) DO NOTHING""",
                    (user_id, base_revision + 1, snapshot_json, xieyi_json, focus_json, calibration_json, memory_json, now),
                )
                if ins.rowcount == 1:
                    return True, base_revision + 1, None
                _execute(
                    conn, kind,
                    """UPDATE workspaces
                       SET revision = CASE WHEN revision > ? THEN revision + 1 ELSE ? + 1 END,
                           snapshot_json = ?, xieyi_json = ?, focus_json = ?, calibration_json = ?, memory_json = ?, updated_at = ?
                       WHERE user_id = ?""",
                    (base_revision, base_revision, snapshot_json, xieyi_json, focus_json, calibration_json, memory_json, now, user_id),
                )
            row = _fetchone(conn, kind, "SELECT revision FROM workspaces WHERE user_id = ?", (user_id,))
            return True, int(row["revision"]) if row else base_revision + 1, None

        cur = _execute(
            conn, kind,
            """UPDATE workspaces
               SET revision = ? + 1,
                   snapshot_json = ?, xieyi_json = ?, focus_json = ?, calibration_json = ?, memory_json = ?, updated_at = ?
               WHERE user_id = ? AND revision <= ?""",
            (base_revision, snapshot_json, xieyi_json, focus_json, calibration_json, memory_json, now, user_id, base_revision),
        )
        if cur.rowcount == 1:
            return True, base_revision + 1, None

        row = _fetchone(conn, kind, "SELECT * FROM workspaces WHERE user_id = ?", (user_id,))
        if row is not None:
            return False, int(row["revision"]), row

        ins = _execute(
            conn, kind,
            """INSERT INTO workspaces (user_id, revision, snapshot_json, xieyi_json, focus_json, calibration_json, memory_json, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(user_id) DO NOTHING""",
            (user_id, base_revision + 1, snapshot_json, xieyi_json, focus_json, calibration_json, memory_json, now),
        )
        if ins.rowcount == 1:
            return True, base_revision + 1, None

        row = _fetchone(conn, kind, "SELECT * FROM workspaces WHERE user_id = ?", (user_id,))
        return False, int(row["revision"]) if row else base_revision + 1, row


def get_profile_record(user_id: str) -> dict[str, Any] | None:
    ensure_db()
    with _connect() as (kind, conn):
        return _fetchone(conn, kind, "SELECT * FROM user_profiles WHERE user_id = ?", (user_id,))


def upsert_profile_record(*, user_id: str, profile_json: str, feedback_json: str, now: str) -> None:
    ensure_db()
    with _connect() as (kind, conn):
        existing = _fetchone(conn, kind, "SELECT user_id FROM user_profiles WHERE user_id = ?", (user_id,))
        if existing:
            _execute(
                conn, kind,
                "UPDATE user_profiles SET profile_json = ?, feedback_json = ?, updated_at = ? WHERE user_id = ?",
                (profile_json, feedback_json, now, user_id),
            )
        else:
            _execute(
                conn, kind,
                "INSERT INTO user_profiles (user_id, profile_json, feedback_json, updated_at) VALUES (?, ?, ?, ?)",
                (user_id, profile_json, feedback_json, now),
            )


def list_subscriptions_records(user_id: str) -> list[dict[str, Any]]:
    ensure_db()
    with _connect() as (kind, conn):
        return _fetchall(conn, kind, "SELECT * FROM subscriptions WHERE user_id = ? ORDER BY created_at DESC", (user_id,))


def create_subscription_record(*, sub_id: str, user_id: str, name: str, url: str, kind_val: str, keywords_json: str, enabled: int, now: str) -> dict[str, Any]:
    ensure_db()
    with _connect() as (kind, conn):
        _execute(
            conn, kind,
            """INSERT INTO subscriptions (id, user_id, name, url, kind, keywords_json, enabled, last_checked_at, last_status, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 'pending', ?)""",
            (sub_id, user_id, name, url, kind_val, keywords_json, enabled, now),
        )
        return _fetchone(conn, kind, "SELECT * FROM subscriptions WHERE id = ?", (sub_id,)) or {}


def update_subscription_status(sub_id: str, *, checked_at: str, status: str) -> None:
    ensure_db()
    with _connect() as (kind, conn):
        _execute(conn, kind, "UPDATE subscriptions SET last_checked_at = ?, last_status = ? WHERE id = ?", (checked_at, status, sub_id))


def delete_subscription_record(user_id: str, sub_id: str) -> bool:
    ensure_db()
    with _connect() as (kind, conn):
        cur = _execute(conn, kind, "DELETE FROM subscriptions WHERE id = ? AND user_id = ?", (sub_id, user_id))
        return cur.rowcount > 0


def insert_inbox_item_if_new(
    *, item_id: str, user_id: str, item_kind: str, title: str, summary: str, payload_json: str, source_key: str, relevance_score: int, now: str
) -> dict[str, Any] | None:
    ensure_db()
    with _connect() as (kind, conn):
        existing = _fetchone(conn, kind, "SELECT id FROM inbox_items WHERE user_id = ? AND source_key = ?", (user_id, source_key))
        if existing:
            return None
        _execute(
            conn, kind,
            """INSERT INTO inbox_items (id, user_id, kind, title, summary, payload_json, source_key, relevance_score, status, created_at, resolved_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'unread', ?, NULL)""",
            (item_id, user_id, item_kind, title, summary, payload_json, source_key, relevance_score, now),
        )
        return _fetchone(conn, kind, "SELECT * FROM inbox_items WHERE id = ?", (item_id,))


def get_inbox_item_by_source_key(user_id: str, source_key: str) -> dict[str, Any] | None:
    ensure_db()
    with _connect() as (kind, conn):
        return _fetchone(conn, kind, "SELECT * FROM inbox_items WHERE user_id = ? AND source_key = ?", (user_id, source_key))


def update_inbox_payload(user_id: str, item_id: str, *, payload_json: str) -> None:
    ensure_db()
    with _connect() as (kind, conn):
        _execute(
            conn, kind,
            "UPDATE inbox_items SET payload_json = ? WHERE id = ? AND user_id = ?",
            (payload_json, item_id, user_id),
        )


def list_inbox_records(user_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
    ensure_db()
    with _connect() as (kind, conn):
        return _fetchall(conn, kind, "SELECT * FROM inbox_items WHERE user_id = ? ORDER BY created_at DESC LIMIT ?", (user_id, limit))


def count_unread_inbox(user_id: str) -> int:
    ensure_db()
    with _connect() as (kind, conn):
        row = _fetchone(conn, kind, "SELECT COUNT(*) AS cnt FROM inbox_items WHERE user_id = ? AND status = 'unread'", (user_id,))
        return int(row["cnt"]) if row else 0


def update_inbox_status(user_id: str, item_id: str, *, status: str, resolved_at: str) -> dict[str, Any] | None:
    ensure_db()
    with _connect() as (kind, conn):
        cur = _execute(
            conn, kind,
            "UPDATE inbox_items SET status = ?, resolved_at = ? WHERE id = ? AND user_id = ?",
            (status, resolved_at, item_id, user_id),
        )
        if cur.rowcount == 0:
            return None
        return _fetchone(conn, kind, "SELECT * FROM inbox_items WHERE id = ?", (item_id,))


def get_app_meta(key: str) -> str | None:
    ensure_db()
    with _connect() as (kind, conn):
        row = _fetchone(conn, kind, "SELECT value FROM app_meta WHERE key = ?", (key,))
        return str(row["value"]) if row else None


def set_app_meta(key: str, value: str, now: str) -> None:
    ensure_db()
    with _connect() as (kind, conn):
        existing = _fetchone(conn, kind, "SELECT key FROM app_meta WHERE key = ?", (key,))
        if existing:
            _execute(conn, kind, "UPDATE app_meta SET value = ?, updated_at = ? WHERE key = ?", (value, now, key))
        else:
            _execute(conn, kind, "INSERT INTO app_meta (key, value, updated_at) VALUES (?, ?, ?)", (key, value, now))

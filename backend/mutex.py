"""批次写锁：冲坯 / 浮选槽 / 垛位争用。"""
from __future__ import annotations

import contextlib
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Iterator

from backend.rules import RuleError

STEAM_TAG_LOCK = "蒸煮贴签锁"

# 进程内互斥：与锁面落库配合，保证同一冲坯的结批/贴签临界区串行。
_GUARD = threading.RLock()


def steam_tag_lock_key(blank_id: int) -> str:
    """锁面：蒸煮贴签锁（按冲坯分键）。"""
    return f"{STEAM_TAG_LOCK}:{int(blank_id)}"


@contextlib.contextmanager
def steam_tag_guard(
    conn: sqlite3.Connection, blank_id: int, holder: str, note: str = ""
) -> Iterator[str]:
    """蒸煮贴签锁临界区：进程内互斥 + 锁面落库，退出即释放。"""
    key = steam_tag_lock_key(blank_id)
    with _GUARD:
        acquire(conn, key, holder, note)
        try:
            yield key
        finally:
            try:
                release(conn, key, holder)
            except RuleError:
                pass


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def acquire(conn: sqlite3.Connection, lock_key: str, holder: str, note: str = "") -> dict:
    row = conn.execute("SELECT * FROM flow_locks WHERE lock_key=?", (lock_key,)).fetchone()
    if row and row["holder"] != holder:
        raise RuleError(f"锁已被 {row['holder']} 占用")
    conn.execute(
        """
        INSERT INTO flow_locks(lock_key, holder, note, since)
        VALUES(?,?,?,?)
        ON CONFLICT(lock_key) DO UPDATE SET holder=excluded.holder, note=excluded.note, since=excluded.since
        """,
        (lock_key, holder, note, _now()),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM flow_locks WHERE lock_key=?", (lock_key,)).fetchone())


def release(conn: sqlite3.Connection, lock_key: str, holder: str) -> None:
    row = conn.execute("SELECT * FROM flow_locks WHERE lock_key=?", (lock_key,)).fetchone()
    if not row:
        return
    if row["holder"] != holder:
        raise RuleError("无权释放他人持有的锁")
    conn.execute("DELETE FROM flow_locks WHERE lock_key=?", (lock_key,))
    conn.commit()


def list_locks(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM flow_locks ORDER BY lock_key")]


def touch(conn: sqlite3.Connection, lock_key: str, holder: str) -> None:
    """续租：仅持有人可刷新时间戳。"""
    row = conn.execute("SELECT * FROM flow_locks WHERE lock_key=?", (lock_key,)).fetchone()
    if not row:
        raise RuleError("锁不存在")
    if row["holder"] != holder:
        raise RuleError("非持有人无法续租")
    conn.execute("UPDATE flow_locks SET since=? WHERE lock_key=?", (_now(), lock_key))
    conn.commit()
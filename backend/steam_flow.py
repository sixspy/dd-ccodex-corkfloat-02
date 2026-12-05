"""蒸煮消毒结批。"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from backend import mutex
from backend.policy import audit, latest_aperture_formal, require_steam_entry
from backend.rules import (
    RuleError,
    assert_aperture_promoted,
    assert_steam_cycle_full,
    steam_cycle_full,
    steam_elapsed_min,
)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def open_steam_batch(
    conn: sqlite3.Connection,
    *,
    batch_code: str,
    blank_id: int,
    pick_id: int,
    minutes: int,
    temp_c: float,
    operator: str,
    note: str = "",
) -> dict[str, Any]:
    require_steam_entry(conn, blank_id)
    pick = conn.execute("SELECT * FROM aperture_picks WHERE id=?", (pick_id,)).fetchone()
    assert_aperture_promoted(dict(pick) if pick else None)
    if int(pick["blank_id"]) != int(blank_id):
        raise RuleError("检选与冲坯不匹配")
    dup = conn.execute("SELECT id FROM steam_batches WHERE batch_code=?", (batch_code,)).fetchone()
    if dup:
        raise RuleError("消毒批次号重复")
    open_row = conn.execute(
        "SELECT id FROM steam_batches WHERE blank_id=? AND closed=0", (blank_id,)
    ).fetchone()
    if open_row:
        raise RuleError("该冲坯已有未结批消毒单")
    if minutes < 15 or temp_c < 95:
        raise RuleError("蒸煮参数不足")
    conn.execute(
        """
        INSERT INTO steam_batches(batch_code, blank_id, pick_id, minutes, temp_c, grade, closed, opened_at, operator, note)
        VALUES(?,?,?,?,?, '合格', 0, ?, ?, ?)
        """,
        (batch_code, blank_id, pick_id, minutes, temp_c, _now(), operator, note),
    )
    conn.execute("UPDATE cork_blanks SET status='消毒中' WHERE id=?", (blank_id,))
    conn.commit()
    audit(conn, operator, "steam_open", batch_code, f"{minutes}min/{temp_c}C")
    return dict(conn.execute("SELECT * FROM steam_batches WHERE batch_code=?", (batch_code,)).fetchone())


def close_steam_batch(conn: sqlite3.Connection, batch_id: int, operator: str, grade: str = "合格") -> dict[str, Any]:
    batch = conn.execute("SELECT * FROM steam_batches WHERE id=?", (batch_id,)).fetchone()
    if not batch:
        raise RuleError("消毒批次不存在")
    if batch["closed"]:
        raise RuleError("已结批")
    blank_id = int(batch["blank_id"])
    holder = f"{operator}#{uuid.uuid4().hex[:8]}"
    # 路线甲口径：满时回执与贴签共提交，未满则签表不增行；蒸煮贴签锁串行临界区。
    with mutex.steam_tag_guard(conn, blank_id, holder, "close_steam_batch"):
        batch = conn.execute("SELECT * FROM steam_batches WHERE id=?", (batch_id,)).fetchone()
        if batch["closed"]:
            raise RuleError("已结批")
        assert_steam_cycle_full(dict(batch))
        formal = latest_aperture_formal(conn, blank_id)
        assert_aperture_promoted(formal)
        cur = conn.execute(
            "UPDATE steam_batches SET closed=1, closed_at=?, grade=? WHERE id=? AND closed=0",
            (_now(), grade, batch_id),
        )
        if cur.rowcount != 1:
            raise RuleError("已结批")
        conn.execute("UPDATE cork_blanks SET status='已消毒' WHERE id=?", (blank_id,))
        conn.commit()
        audit(conn, operator, "steam_close", batch["batch_code"], grade)
    return dict(conn.execute("SELECT * FROM steam_batches WHERE id=?", (batch_id,)).fetchone())


def list_steam(conn: sqlite3.Connection, closed: int | None = None) -> list[dict[str, Any]]:
    if closed is None:
        rows = conn.execute("SELECT * FROM steam_batches ORDER BY id DESC").fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM steam_batches WHERE closed=? ORDER BY id DESC", (closed,)
        ).fetchall()
    now = datetime.now(timezone.utc)
    items: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["cycle_full"] = steam_cycle_full(d, now)
        d["elapsed_min"] = steam_elapsed_min(d, now)
        items.append(d)
    return items
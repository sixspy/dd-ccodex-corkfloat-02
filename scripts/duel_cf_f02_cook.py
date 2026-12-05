#!/usr/bin/env python3
"""corkfloat-02 对打脚本：蒸煮贴签锁争用 —— 复现/验证「双贴双成」。

主链路：蒸煮未满时禁贴孔径合格签。锁面：蒸煮贴签锁。
用法：
    python3 scripts/duel_cf_f02_cook.py
退出码：
    0 = 单贴单成（锁与门禁生效）
    1 = 双贴双成 / 锁残留（争用复现，主链路被破）
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_tmp = tempfile.NamedTemporaryFile(prefix="cf02-duel-", suffix=".db", delete=False)
_tmp.close()
os.environ.setdefault("CORKFLOAT_DB", _tmp.name)

from backend import aperture_flow, blank_flow, float_seal_flow, steam_flow  # noqa: E402
from backend.db import bootstrap  # noqa: E402
from backend.rules import RuleError  # noqa: E402

ROUNDS = 5


def backdate(conn: sqlite3.Connection, batch_id: int, minutes: int) -> None:
    opened = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        conn.execute("UPDATE steam_batches SET opened_at=? WHERE id=?", (opened, batch_id))
        conn.commit()
    except sqlite3.OperationalError:
        pass  # 旧库无计时列：结批本无门禁


def drive_to_sealed_blank(conn: sqlite3.Connection, tag: str) -> int:
    b = blank_flow.register_blank(
        conn, batch_code=f"BLK-{tag}", forest_lot="对打林", grain_count=800, nominal_mm=24.0, operator="duel"
    )
    blank_flow.promote_blank_status(conn, b["id"], "duel")
    r = float_seal_flow.open_float_run(conn, run_code=f"FR-{tag}", blank_id=b["id"], tank_id=1, operator="duel")
    s = float_seal_flow.record_seal_draft(
        conn, seal_code=f"FS-{tag}", run_id=r["id"], measured_rd=218.5, density_grade="中档", operator="duel"
    )
    float_seal_flow.finalize_seal(conn, s["id"], "duel")
    return int(b["id"])


def drive_to_steam_open(conn: sqlite3.Connection, tag: str) -> dict:
    blank_id = drive_to_sealed_blank(conn, tag)
    p = aperture_flow.create_pick_draft(
        conn, pick_code=f"AP-{tag}", blank_id=blank_id, target_mm=24.0, measured_mm=24.01, ovality_pct=0.3, operator="duel"
    )
    aperture_flow.promote_pick_formal(conn, p["id"], "duel")
    st = steam_flow.open_steam_batch(
        conn, batch_code=f"ST-{tag}", blank_id=blank_id, pick_id=p["id"], minutes=15, temp_c=102.0, operator="duel"
    )
    return {"blank_id": blank_id, "pick_id": p["id"], "batch_id": st["id"], "steam_code": f"ST-{tag}"}


def duel(fn) -> list[str]:
    barrier = threading.Barrier(2)
    out: list[str] = []
    guard = threading.Lock()

    def worker() -> None:
        barrier.wait(timeout=10)
        try:
            fn()
            with guard:
                out.append("ok")
        except RuleError as e:
            with guard:
                out.append(f"err:{e}")

    ts = [threading.Thread(target=worker, name=f"duel-{i}") for i in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=15)
    return out


def audit_count(conn: sqlite3.Connection, action: str, ref_key: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM policy_audit WHERE action=? AND ref_key=?", (action, ref_key)
    ).fetchone()
    return int(row["c"])


def main() -> int:
    conn = bootstrap()
    bad = 0

    for i in range(ROUNDS):
        tag = f"d1-{i}-{uuid.uuid4().hex[:6]}"
        ctx = drive_to_steam_open(conn, tag)
        backdate(conn, ctx["batch_id"], 20)
        out = duel(lambda: steam_flow.close_steam_batch(conn, ctx["batch_id"], "dueler"))
        wins = sum(1 for o in out if o == "ok")
        receipts = audit_count(conn, "steam_close", ctx["steam_code"])
        ok = wins == 1 and receipts == 1
        bad += 0 if ok else 1
        verdict = "单贴单成" if ok else "双贴双成"
        print(f"[结批对打] 轮{i}: 胜{wins} 回执{receipts} -> {verdict}  {out}")

    for i in range(ROUNDS):
        tag = f"d2-{i}-{uuid.uuid4().hex[:6]}"
        blank_id = drive_to_sealed_blank(conn, tag)
        p = aperture_flow.create_pick_draft(
            conn, pick_code=f"AP-{tag}", blank_id=blank_id, target_mm=24.0,
            measured_mm=24.01, ovality_pct=0.3, operator="duel",
        )
        out = duel(lambda: aperture_flow.promote_pick_formal(conn, p["id"], "dueler"))
        wins = sum(1 for o in out if o == "ok")
        receipts = audit_count(conn, "aperture_formal", f"AP-{tag}")
        ok = wins == 1 and receipts == 1
        bad += 0 if ok else 1
        verdict = "单贴单成" if ok else "双贴双成"
        print(f"[贴签对打] 轮{i}: 胜{wins} 回执{receipts} -> {verdict}  {out}")

    locks = conn.execute(
        "SELECT lock_key, holder FROM flow_locks WHERE lock_key LIKE '蒸煮贴签锁%'"
    ).fetchall()
    print(f"[锁面] 蒸煮贴签锁残留: {len(locks)}")
    for row in locks:
        print(f"  残留 {row['lock_key']} <- {row['holder']}")

    if bad or locks:
        print(f"结论: 争用复现 —— {bad} 轮双贴双成，主链路「蒸煮未满时禁贴孔径合格签」被破")
        return 1
    print("结论: 单贴单成 —— 蒸煮贴签锁与未满门禁生效")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

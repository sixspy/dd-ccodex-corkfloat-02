"""corkfloat-02 · 断言争用：双贴双成。

两个请求同时对打同一批次的结批贴签 / 同一检选的升正式，
「蒸煮贴签锁」下须单贴单成：恰一成、恰一行签表回执。
"""
from __future__ import annotations

import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from backend import aperture_flow, blank_flow, float_seal_flow, steam_flow
from backend.db import bootstrap
from backend.rules import RuleError


@pytest.fixture(scope="module")
def conn(tmp_path_factory):
    c = bootstrap(tmp_path_factory.mktemp("cf02race") / "race.db")
    yield c
    c.close()


def _backdate(conn: sqlite3.Connection, batch_id: int, minutes: int) -> None:
    opened = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        conn.execute("UPDATE steam_batches SET opened_at=? WHERE id=?", (opened, batch_id))
        conn.commit()
    except sqlite3.OperationalError:
        pass  # 旧库无计时列：结批本无门禁，争用窗口照旧复现


def _drive_to_sealed_blank(conn: sqlite3.Connection, tag: str) -> int:
    b = blank_flow.register_blank(
        conn, batch_code=f"BLK-{tag}", forest_lot="争用林", grain_count=800, nominal_mm=24.0, operator="t"
    )
    blank_flow.promote_blank_status(conn, b["id"], "t")
    r = float_seal_flow.open_float_run(conn, run_code=f"FR-{tag}", blank_id=b["id"], tank_id=1, operator="t")
    s = float_seal_flow.record_seal_draft(
        conn, seal_code=f"FS-{tag}", run_id=r["id"], measured_rd=218.5, density_grade="中档", operator="t"
    )
    float_seal_flow.finalize_seal(conn, s["id"], "t")
    return int(b["id"])


def _drive_to_steam_open(conn: sqlite3.Connection, tag: str) -> dict:
    blank_id = _drive_to_sealed_blank(conn, tag)
    p = aperture_flow.create_pick_draft(
        conn, pick_code=f"AP-{tag}", blank_id=blank_id, target_mm=24.0, measured_mm=24.01, ovality_pct=0.3, operator="t"
    )
    aperture_flow.promote_pick_formal(conn, p["id"], "t")
    st = steam_flow.open_steam_batch(
        conn, batch_code=f"ST-{tag}", blank_id=blank_id, pick_id=p["id"], minutes=15, temp_c=102.0, operator="t"
    )
    return {"blank_id": blank_id, "pick_id": p["id"], "batch_id": st["id"], "steam_code": f"ST-{tag}"}


def _duel(fn) -> list[str]:
    """双线程同时对打同一动作，返回 ['ok'|'err', ...]。"""
    barrier = threading.Barrier(2)
    out: list[str] = []
    guard = threading.Lock()

    def worker() -> None:
        barrier.wait(timeout=10)
        try:
            fn()
            with guard:
                out.append("ok")
        except RuleError:
            with guard:
                out.append("err")

    ts = [threading.Thread(target=worker, name=f"duel-{i}") for i in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=15)
    return out


def _audit_count(conn: sqlite3.Connection, action: str, ref_key: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM policy_audit WHERE action=? AND ref_key=?", (action, ref_key)
    ).fetchone()
    return int(row["c"])


def test_race_close_single_winner(conn):
    """结批贴签对打：双贴不得双成，签表回执恰一行。"""
    for round_i in range(5):
        tag = f"rc{round_i}-{uuid.uuid4().hex[:6]}"
        ctx = _drive_to_steam_open(conn, tag)
        _backdate(conn, ctx["batch_id"], 20)  # 满时后双结批对打
        out = _duel(lambda: steam_flow.close_steam_batch(conn, ctx["batch_id"], "dueler"))
        assert len(out) == 2, f"第{round_i}轮对打有线程未归: {out}"
        assert out.count("ok") == 1, f"第{round_i}轮双贴双成: {out}"
        assert _audit_count(conn, "steam_close", ctx["steam_code"]) == 1, "结批回执须恰一行"


def test_race_promote_single_winner(conn):
    """孔径贴签对打：双贴不得双成，升正式回执恰一行。"""
    for round_i in range(3):
        tag = f"rp{round_i}-{uuid.uuid4().hex[:6]}"
        blank_id = _drive_to_sealed_blank(conn, tag)
        p = aperture_flow.create_pick_draft(
            conn,
            pick_code=f"AP-{tag}",
            blank_id=blank_id,
            target_mm=24.0,
            measured_mm=24.01,
            ovality_pct=0.3,
            operator="t",
        )
        out = _duel(lambda: aperture_flow.promote_pick_formal(conn, p["id"], "dueler"))
        assert len(out) == 2, f"第{round_i}轮对打有线程未归: {out}"
        assert out.count("ok") == 1, f"第{round_i}轮双贴双成: {out}"
        assert _audit_count(conn, "aperture_formal", f"AP-{tag}") == 1, "升正式回执须恰一行"
        mode = conn.execute("SELECT mode FROM aperture_picks WHERE id=?", (p["id"],)).fetchone()["mode"]
        assert mode == "正式"

"""corkfloat-02 · 断言乙：页假可贴。

孔径页/计时页不得把「蒸煮未满」刷成「可贴/可结」；
页面闸门须由服务端计时口径驱动（cycle_full / cook_incomplete）。
"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from backend import aperture_flow, blank_flow, float_seal_flow, steam_flow
from backend.db import bootstrap

ROOT = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_aperture_page_gates_tag_on_cook():
    """孔径页：须读取蒸煮计时，并在未满时禁用贴签（升正式）。"""
    src = _read("frontend/js/views/aperture_desk.js")
    assert "/api/steam/batches" in src, "孔径页须加载蒸煮计时状态"
    assert "cook_incomplete" in src, "孔径页须按未满标记禁用贴签按钮"
    assert "蒸煮未满" in src, "孔径页须明示蒸煮未满禁贴"


def test_steam_page_shows_timer_and_gates_close():
    """计时页：须展示开蒸计时，未满时结批按钮不可用。"""
    src = _read("frontend/js/views/steam_desk.js")
    assert "opened_at" in src, "计时页须展示开蒸时间"
    assert "cycle_full" in src, "计时页须按满时口径闸门结批"
    assert "未满" in src, "计时页须明示未满状态"


def test_dashboard_page_shows_incomplete_cook():
    """总览页：须暴露蒸煮未满计数。"""
    src = _read("frontend/js/app.js")
    assert "steam_incomplete" in src, "总览页须展示蒸煮未满计数"


@pytest.fixture()
def conn(tmp_path):
    c = bootstrap(tmp_path / "mirage.db")
    yield c
    c.close()


def _backdate(conn: sqlite3.Connection, batch_id: int, minutes: int) -> None:
    opened = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute("UPDATE steam_batches SET opened_at=? WHERE id=?", (opened, batch_id))
    conn.commit()


def _drive_to_steam_open(conn: sqlite3.Connection, tag: str) -> dict:
    b = blank_flow.register_blank(
        conn, batch_code=f"BLK-{tag}", forest_lot="晨检争议林", grain_count=800, nominal_mm=24.0, operator="t"
    )
    blank_flow.promote_blank_status(conn, b["id"], "t")
    r = float_seal_flow.open_float_run(conn, run_code=f"FR-{tag}", blank_id=b["id"], tank_id=1, operator="t")
    s = float_seal_flow.record_seal_draft(
        conn, seal_code=f"FS-{tag}", run_id=r["id"], measured_rd=218.5, density_grade="中档", operator="t"
    )
    float_seal_flow.finalize_seal(conn, s["id"], "t")
    p = aperture_flow.create_pick_draft(
        conn, pick_code=f"AP-{tag}", blank_id=b["id"], target_mm=24.0, measured_mm=24.01, ovality_pct=0.3, operator="t"
    )
    aperture_flow.promote_pick_formal(conn, p["id"], "t")
    st = steam_flow.open_steam_batch(
        conn, batch_code=f"ST-{tag}", blank_id=b["id"], pick_id=p["id"], minutes=15, temp_c=102.0, operator="t"
    )
    return {"blank_id": b["id"], "pick_id": p["id"], "batch_id": st["id"], "steam_code": f"ST-{tag}"}


def test_steam_list_exposes_cycle_timer(conn):
    """计时口径须由服务端给出：未满 → cycle_full=False，回拨满时 → True。"""
    ctx = _drive_to_steam_open(conn, f"m1-{uuid.uuid4().hex[:6]}")
    items = {s["batch_code"]: s for s in steam_flow.list_steam(conn)}
    cur = items[ctx["steam_code"]]
    assert cur["cycle_full"] is False, "新开的蒸煮批次须为未满"
    assert cur["elapsed_min"] <= 1
    _backdate(conn, ctx["batch_id"], 20)
    cur = {s["batch_code"]: s for s in steam_flow.list_steam(conn)}[ctx["steam_code"]]
    assert cur["cycle_full"] is True, "回拨满时后须为可结"
    assert cur["elapsed_min"] >= 20


def test_picks_flag_cook_incomplete_until_full_close(conn):
    """贴签口径：未满时检选行须带 cook_incomplete，满时结批后解除。"""
    ctx = _drive_to_steam_open(conn, f"m2-{uuid.uuid4().hex[:6]}")
    d2 = aperture_flow.create_pick_draft(
        conn,
        pick_code=f"APX-{ctx['batch_id']}",
        blank_id=ctx["blank_id"],
        target_mm=24.0,
        measured_mm=24.02,
        ovality_pct=0.3,
        operator="t",
    )
    picks = {p["pick_code"]: p for p in aperture_flow.list_picks(conn, ctx["blank_id"])}
    assert picks[d2["pick_code"]]["cook_incomplete"] is True, "未满时孔径页须显示禁贴"
    _backdate(conn, ctx["batch_id"], 20)
    steam_flow.close_steam_batch(conn, ctx["batch_id"], "t")
    picks = {p["pick_code"]: p for p in aperture_flow.list_picks(conn, ctx["blank_id"])}
    assert picks[d2["pick_code"]]["cook_incomplete"] is False, "满时结批后须解除禁贴"

"""corkfloat-02 · 主链路「蒸煮未满时禁贴孔径合格签」。

断言甲：未满仍增正式签（贴签门禁）。
库假可出：未满时成品库不得放行入垛/出库。
口径（路线甲）：满时回执与贴签共提交，未满则签表不增行，不可预贴正式签。
"""
from __future__ import annotations

import os
import tempfile
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
os.environ["CORKFLOAT_DB"] = _tmp.name

from app import app, conn  # noqa: E402
from backend.db import bootstrap  # noqa: E402


@pytest.fixture(scope="module")
def client():
    bootstrap()
    with TestClient(app) as c:
        yield c


def _login(client: TestClient, user="corker", password="float-demo") -> dict:
    r = client.post("/api/login", json={"username": user, "password": password})
    assert r.status_code == 200, r.text
    return {"X-Token": r.json()["token"]}


def _tag(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _audit_count(action: str, ref_key: str) -> int:
    row = conn().execute(
        "SELECT COUNT(*) AS c FROM policy_audit WHERE action=? AND ref_key=?",
        (action, ref_key),
    ).fetchone()
    return int(row["c"])


def _backdate_opened(batch_id: int, minutes: int) -> None:
    """把开蒸时间回拨，模拟蒸煮已达满时。"""
    opened = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn().execute("UPDATE steam_batches SET opened_at=? WHERE id=?", (opened, batch_id))
    conn().commit()


def _drive_to_steam_open(client: TestClient, h: dict, tag: str) -> dict:
    """登记→待浮选→开浮选→封存→检选草稿→升正式→开消毒(15min)。返回各环节 id。"""
    r = client.post(
        "/api/blanks",
        headers=h,
        json={"batch_code": f"BLK-{tag}", "forest_lot": "晨检争议林", "grain_count": 800, "nominal_mm": 24.0},
    )
    assert r.status_code == 200, r.text
    blank_id = r.json()["item"]["id"]
    r = client.post(f"/api/blanks/{blank_id}/ready", headers=h)
    assert r.status_code == 200, r.text
    r = client.post("/api/float/runs", headers=h, json={"run_code": f"FR-{tag}", "blank_id": blank_id, "tank_id": 1})
    assert r.status_code == 200, r.text
    run_id = r.json()["item"]["id"]
    r = client.post(
        "/api/float/seals",
        headers=h,
        json={"seal_code": f"FS-{tag}", "run_id": run_id, "measured_rd": 218.5, "density_grade": "中档"},
    )
    assert r.status_code == 200, r.text
    seal_id = r.json()["item"]["id"]
    r = client.post(f"/api/float/seals/{seal_id}/finalize", headers=h)
    assert r.status_code == 200, r.text
    r = client.post(
        "/api/aperture/picks",
        headers=h,
        json={"pick_code": f"AP-{tag}", "blank_id": blank_id, "target_mm": 24.0, "measured_mm": 24.01, "ovality_pct": 0.3},
    )
    assert r.status_code == 200, r.text
    pick_id = r.json()["item"]["id"]
    r = client.post(f"/api/aperture/picks/{pick_id}/formal", headers=h)
    assert r.status_code == 200, r.text
    r = client.post(
        "/api/steam/batches",
        headers=h,
        json={"batch_code": f"ST-{tag}", "blank_id": blank_id, "pick_id": pick_id, "minutes": 15, "temp_c": 102},
    )
    assert r.status_code == 200, r.text
    return {
        "blank_id": blank_id,
        "pick_id": pick_id,
        "batch_id": r.json()["item"]["id"],
        "steam_code": f"ST-{tag}",
        "tag": tag,
    }


def test_incomplete_cook_close_rejected(client):
    """计时联改：蒸煮周期未满，结批贴签须被拒，且签表（回执）不增行。"""
    h = _login(client)
    ctx = _drive_to_steam_open(client, h, _tag("cclose"))
    r = client.post(f"/api/steam/batches/{ctx['batch_id']}/close", headers=h)
    assert r.status_code == 400, f"未满却结批贴签成功: {r.text}"
    assert "未满" in r.json()["error"]
    assert _audit_count("steam_close", ctx["steam_code"]) == 0, "未满时签表（结批回执）不得增行"
    row = conn().execute("SELECT closed FROM steam_batches WHERE id=?", (ctx["batch_id"],)).fetchone()
    assert int(row["closed"]) == 0


def test_incomplete_cook_tag_rejected(client):
    """断言甲：蒸煮未满时禁贴孔径合格签——升正式须被拒，签表不增行。"""
    h = _login(client)
    ctx = _drive_to_steam_open(client, h, _tag("ctag"))
    pick2 = f"AP2-{ctx['tag']}"
    r = client.post(
        "/api/aperture/picks",
        headers=h,
        json={"pick_code": pick2, "blank_id": ctx["blank_id"], "target_mm": 24.0, "measured_mm": 24.02, "ovality_pct": 0.3},
    )
    assert r.status_code == 200, r.text
    pid2 = r.json()["item"]["id"]
    r = client.post(f"/api/aperture/picks/{pid2}/formal", headers=h)
    assert r.status_code == 400, f"未满仍增正式签: {r.text}"
    assert "蒸煮未满时禁贴孔径合格签" in r.json()["error"]
    assert _audit_count("aperture_formal", pick2) == 0, "未满时签表不得增行"
    mode = conn().execute("SELECT mode FROM aperture_picks WHERE id=?", (pid2,)).fetchone()["mode"]
    assert mode == "草稿", "不可预贴正式签"
    locks = conn().execute(
        "SELECT COUNT(*) AS c FROM flow_locks WHERE lock_key LIKE '蒸煮贴签锁%'"
    ).fetchone()["c"]
    assert int(locks) == 0, "蒸煮贴签锁须随请求释放"


def test_store_blocked_while_cook_incomplete(client):
    """库假可出：蒸煮未满时成品库不得放行入垛/出库。"""
    h = _login(client)
    ctx = _drive_to_steam_open(client, h, _tag("cstore"))
    client.post(f"/api/steam/batches/{ctx['batch_id']}/close", headers=h)  # 未满结批：须被门禁拦下
    r_stack = client.post(
        "/api/stacks",
        headers=h,
        json={
            "stack_code": f"SK-{ctx['tag']}",
            "blank_id": ctx["blank_id"],
            "steam_batch_id": ctx["batch_id"],
            "bay_code": "晨检-01",
            "grain_total": 100,
        },
    )
    assert r_stack.status_code == 400, f"未满时成品库放行进垛: {r_stack.text}"
    stack_id = r_stack.json().get("item", {}).get("id") if r_stack.status_code == 200 else 999999
    r_ship = client.post(
        "/api/ship/orders",
        headers=h,
        json={"order_code": f"SH-{ctx['tag']}", "stack_id": stack_id, "grains_out": 10, "customer": "晨检客户"},
    )
    assert r_ship.status_code == 400, f"未满时成品库放行出库: {r_ship.text}"
    status = conn().execute("SELECT status FROM cork_blanks WHERE id=?", (ctx["blank_id"],)).fetchone()["status"]
    assert status != "已消毒"


def test_full_cycle_close_tag_and_ship_ok(client):
    """满时正路径：回执与贴签共提交，晨检贴签、入垛、出库放行。"""
    h = _login(client)
    ctx = _drive_to_steam_open(client, h, _tag("cfull"))
    _backdate_opened(ctx["batch_id"], minutes=20)
    r = client.post(f"/api/steam/batches/{ctx['batch_id']}/close", headers=h)
    assert r.status_code == 200, r.text
    assert int(r.json()["item"]["closed"]) == 1
    assert _audit_count("steam_close", ctx["steam_code"]) == 1, "满时回执须落库一次"
    pick2 = f"AP2-{ctx['tag']}"
    r = client.post(
        "/api/aperture/picks",
        headers=h,
        json={"pick_code": pick2, "blank_id": ctx["blank_id"], "target_mm": 24.0, "measured_mm": 24.02, "ovality_pct": 0.3},
    )
    assert r.status_code == 200, r.text
    pid2 = r.json()["item"]["id"]
    r = client.post(f"/api/aperture/picks/{pid2}/formal", headers=h)
    assert r.status_code == 200, f"满时结批后晨检贴签须放行: {r.text}"
    assert _audit_count("aperture_formal", pick2) == 1
    r = client.post(
        "/api/stacks",
        headers=h,
        json={
            "stack_code": f"SK-{ctx['tag']}",
            "blank_id": ctx["blank_id"],
            "steam_batch_id": ctx["batch_id"],
            "bay_code": "晨检-02",
            "grain_total": 100,
        },
    )
    assert r.status_code == 200, r.text
    stack_id = r.json()["item"]["id"]
    r = client.post(
        "/api/ship/orders",
        headers=h,
        json={"order_code": f"SH-{ctx['tag']}", "stack_id": stack_id, "grains_out": 10, "customer": "晨检客户"},
    )
    assert r.status_code == 200, r.text

"""hivepress-08 · 失败测甲（甲写法 / 同库事务）。

夹具「满位冷库仍写入正式入架」：把冷库容量压到当前占用，再请求入架。
盯点：满位请求不得写入正式入架关系 cold_placements，不得抬高占用
（drum_units.cold_slot 不被改写、cold_board 占用计数零增），且整笔同败零脏增。
"""
from __future__ import annotations

from fastapi import HTTPException

import app as app_mod
from backend import cold_flow, drum_flow, store

COLD_CAPACITY_KEY = "cold_capacity_slots"
PLACE_LOCK = "cold:place"


def _conn():
    return app_mod.db()


def _set_capacity(capacity: int) -> None:
    cold_flow.set_capacity(_conn(), capacity, actor="keeper")


def _board() -> dict:
    return cold_flow.cold_board(_conn())


def _count_placements() -> int:
    return len(store.fetchall(_conn(), "SELECT id FROM cold_placements"))


def _slotted_drum_ids() -> set[int]:
    rows = store.fetchall(
        _conn(),
        "SELECT id FROM drum_units WHERE cold_slot IS NOT NULL AND cold_slot <> ''",
    )
    return {r["id"] for r in rows}


def _sealed_drum(drum_code: str, fill_code: str, kg: float = 30.0) -> tuple[int, int]:
    """造一只已封存桶批的蜜桶（满足入冷位前置：桶批已封存）。"""
    conn = _conn()
    # 开摇蜜场次前置：接通蜂箱湿度计空桩
    from backend import extract_flow, humid_stub

    humid_stub.patch_state(conn, True, 52.0, "keeper")
    # 种子里 colony 2 已锁；开一个结场场次
    supers = store.fetchall(conn, "SELECT id FROM supers WHERE colony_id=2")

    session = extract_flow.open_session(
        conn,
        session_code=f"EX-{drum_code}",
        colony_id=2,
        super_ids=[supers[0]["id"]],
        note="",
        actor="keeper",
    )
    extract_flow.close_session(conn, session["id"], "keeper")
    drum = drum_flow.create_drum(
        conn, drum_code=drum_code, capacity_kg=200.0, actor="keeper"
    )
    fill = drum_flow.draft_fill(
        conn,
        fill_code=fill_code,
        session_id=session["id"],
        drum_id=drum["id"],
        kg_filled=kg,
        as_shadow=False,
        actor="keeper",
    )
    drum_flow.seal_fill(conn, fill["id"], "keeper")
    return drum["id"], fill["id"]


def test_full_slot_rejects_formal_placement_and_keeps_occupancy(client):
    conn = _conn()
    # 冷库容量设为 1：第一次入架即占满
    _set_capacity(1)
    drum_a, fill_a = _sealed_drum("D-FS-A", "F-FS-A")
    drum_b, fill_b = _sealed_drum("D-FS-B", "F-FS-B")

    before_board = _board()
    assert before_board["capacity_slots"] == 1
    assert before_board["occupied_slots"] == 0
    assert before_board["is_full"] is False

    # 第一次入架成功，冷库占满
    ok = drum_flow.place_cold(conn, drum_a, "C-FS-01", fill_a, "keeper")
    assert ok["slot_code"] == "C-FS-01"

    full_board = _board()
    assert full_board["occupied_slots"] == 1
    assert full_board["available_slots"] == 0
    assert full_board["is_full"] is True
    placements_after_first = _count_placements()
    slotted_after_first = _slotted_drum_ids()
    assert drum_a in slotted_after_first
    assert drum_b not in slotted_after_first

    # 满位攻击：第二只桶仍想入架 —— 必须整笔拒绝（400 策略错误）
    raised = False
    try:
        drum_flow.place_cold(conn, drum_b, "C-FS-02", fill_b, "keeper")
    except HTTPException:
        raise
    except Exception as exc:  # PolicyError 等业务拒绝
        raised = True
        assert "满" in str(exc) or "容量" in str(exc)
    assert raised, "满位冷库必须拒绝正式入架"

    # 同败零脏增：正式入架关系零增
    assert _count_placements() == placements_after_first
    # 占用计数零增、未把第二只桶标成占用
    after_board = _board()
    assert after_board["occupied_slots"] == 1
    assert after_board["available_slots"] == 0
    assert after_board["is_full"] is True
    assert _slotted_drum_ids() == slotted_after_first
    assert drum_b not in _slotted_drum_ids()
    # 第二只桶自身 cold_slot 仍为空
    drum_b_row = store.fetchone(conn, "SELECT cold_slot FROM drum_units WHERE id=?", (drum_b,))
    assert not drum_b_row["cold_slot"]


def test_full_slot_rejected_over_http_with_zero_dirty_growth(client, auth):
    # 容量 1，先经 HTTP 占满
    _set_capacity(1)
    drum_a, fill_a = _sealed_drum("D-HTTP-A", "F-HTTP-A")
    drum_b, fill_b = _sealed_drum("D-HTTP-B", "F-HTTP-B")

    first = client.post(
        "/api/cold/place",
        headers=auth,
        json={"drum_id": drum_a, "slot_code": "C-HTTP-01", "fill_id": fill_a},
    )
    assert first.status_code == 200, first.text

    placements_before = len(client.get("/api/cold/placements", headers=auth).json())
    attack = client.post(
        "/api/cold/place",
        headers=auth,
        json={"drum_id": drum_b, "slot_code": "C-HTTP-02", "fill_id": fill_b},
    )
    assert attack.status_code == 400, attack.text
    # 假绿防线：满位不得被映成可入
    detail = attack.json()["detail"]
    assert "满" in detail or "容量" in detail

    # 入架关系零增
    placements_after = len(client.get("/api/cold/placements", headers=auth).json())
    assert placements_after == placements_before
    # 占用对账：容量与占用同屏，仍为 1/1 满位
    board = client.get("/api/dashboard", headers=auth).json()["cold"]
    assert board["capacity_slots"] == 1
    assert board["occupied_slots"] == 1
    assert board["available_slots"] == 0
    assert board["is_full"] is True


def test_duplicate_slot_code_is_rejected_without_occupancy_growth(client):
    conn = _conn()
    _set_capacity(3)
    drum_a, fill_a = _sealed_drum("D-DUP-A", "F-DUP-A")
    drum_b, fill_b = _sealed_drum("D-DUP-B", "F-DUP-B")
    drum_flow.place_cold(conn, drum_a, "C-DUP-01", fill_a, "keeper")
    before = _count_placements()

    raised = False
    try:
        drum_flow.place_cold(conn, drum_b, "C-DUP-01", fill_b, "keeper")
    except Exception as exc:
        raised = True
        assert "冷位" in str(exc) or "占用" in str(exc)
    assert raised, "同一冷位不得重复入架"
    assert _count_placements() == before
    assert drum_b not in _slotted_drum_ids()

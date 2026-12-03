"""hivepress-08 · 争用失败测（满位入架令牌）。

冷库只剩一个空位时，两请求争夺同一全局入架令牌 cold:place：
- 持令牌在途的入架为胜方，后到者争用落败以 409 互斥冲突表达；
- 败方既不得新增正式入架关系 cold_placements，也不得抬高占用
  （drum_units.cold_slot 不被改写、cold_board 占用计数零增）；
- 落败在 mutex_traces 留痕，且不留任何脏行。

真实双请求并发见脚本 scripts/race_hp_f08_slot.py；
本文件用确定性持锁方式稳定复现争用落败，避免线程时序抖动。
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

import app as app_mod
from backend import cold_flow, drum_flow, mutex, store
from backend.drum_flow import PLACE_LOCK

ACTOR_A = "keeper"
ACTOR_B = "race-rival"


def _conn():
    return app_mod.db()


def _sealed_drum(drum_code: str, fill_code: str) -> tuple[int, int]:
    from backend import extract_flow, humid_stub

    conn = _conn()
    humid_stub.patch_state(conn, True, 52.0, "keeper")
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
        kg_filled=30.0,
        as_shadow=False,
        actor="keeper",
    )
    drum_flow.seal_fill(conn, fill["id"], "keeper")
    return drum["id"], fill["id"]


def test_loser_of_placement_token_grows_nothing(client):
    conn = _conn()
    # 容量 2，先占 1，只剩 1 个空位，两请求争这最后一个空位的入架令牌
    cold_flow.set_capacity(conn, 2, actor="keeper")
    holder_drum, holder_fill = _sealed_drum("D-RACE-H", "F-RACE-H")
    drum_flow.place_cold(conn, holder_drum, "C-RACE-00", holder_fill, "keeper")

    drum_a, fill_a = _sealed_drum("D-RACE-A", "F-RACE-A")
    drum_b, fill_b = _sealed_drum("D-RACE-B", "F-RACE-B")

    base_placements = len(store.fetchall(conn, "SELECT id FROM cold_placements"))
    base_board = cold_flow.cold_board(conn)
    base_occupied = base_board["occupied_slots"]
    assert base_board["available_slots"] == 1  # 仅剩一个空位

    # 胜方 A 先握住全局入架令牌（入架在途）
    mutex.acquire(conn, PLACE_LOCK, ACTOR_A)

    # 败方 B 争同一令牌：必须 409，且零脏增
    with pytest.raises(HTTPException) as ei:
        drum_flow.place_cold(conn, drum_b, "C-RACE-B", fill_b, ACTOR_B)
    assert ei.value.status_code == 409

    # 败方正式入架关系零增
    assert len(store.fetchall(conn, "SELECT id FROM cold_placements")) == base_placements
    # 败方占用计数零增
    board_after_loss = cold_flow.cold_board(conn)
    assert board_after_loss["occupied_slots"] == base_occupied
    assert board_after_loss["available_slots"] == 1
    # 败方桶 cold_slot 仍为空
    row = store.fetchone(conn, "SELECT cold_slot FROM drum_units WHERE id=?", (drum_b,))
    assert not row["cold_slot"]
    # 争用落败留痕
    lost = store.fetchall(
        conn,
        "SELECT id FROM mutex_traces WHERE lock_name=? AND outcome='lost' AND actor=?",
        (PLACE_LOCK, ACTOR_B),
    )
    assert lost, "败方须在互斥痕迹留 lost 记录"

    # 胜方 A 完成入架：占用恰好 +1，正式关系恰好 +1，冷库转为满位
    try:
        drum_flow.place_cold(conn, drum_a, "C-RACE-A", fill_a, ACTOR_A)
    finally:
        # place_cold 内部已释放；兜底确保不泄漏令牌
        held = store.fetchone(conn, "SELECT holder FROM mutex_holders WHERE lock_name=?", (PLACE_LOCK,))
        if held and held["holder"] == ACTOR_A:
            mutex.release(conn, PLACE_LOCK, ACTOR_A)

    assert len(store.fetchall(conn, "SELECT id FROM cold_placements")) == base_placements + 1
    final_board = cold_flow.cold_board(conn)
    assert final_board["occupied_slots"] == base_occupied + 1
    assert final_board["available_slots"] == 0
    assert final_board["is_full"] is True

    # 满位后任何后来者（含新桶）都被拒，依旧零增
    drum_c, fill_c = _sealed_drum("D-RACE-C", "F-RACE-C")
    with pytest.raises(Exception):
        drum_flow.place_cold(conn, drum_c, "C-RACE-C", fill_c, "keeper")
    assert len(store.fetchall(conn, "SELECT id FROM cold_placements")) == base_placements + 1
    assert cold_flow.cold_board(conn)["occupied_slots"] == base_occupied + 1


def test_loser_rolls_back_when_capacity_full(client):
    """占满后再争：满位拒绝不得产生任何入架行/占用。"""
    conn = _conn()
    cold_flow.set_capacity(conn, 1, actor="keeper")
    drum_a, fill_a = _sealed_drum("D-RR-A", "F-RR-A")
    drum_b, fill_b = _sealed_drum("D-RR-B", "F-RR-B")
    drum_flow.place_cold(conn, drum_a, "C-RR-01", fill_a, "keeper")

    before = len(store.fetchall(conn, "SELECT id FROM cold_placements"))
    with pytest.raises(Exception):
        drum_flow.place_cold(conn, drum_b, "C-RR-02", fill_b, "keeper")
    assert len(store.fetchall(conn, "SELECT id FROM cold_placements")) == before
    board = cold_flow.cold_board(conn)
    assert board["occupied_slots"] == 1
    assert board["is_full"] is True
    row = store.fetchone(conn, "SELECT cold_slot FROM drum_units WHERE id=?", (drum_b,))
    assert not row["cold_slot"]

"""hivepress-08 · 失败测乙（占用对账假绿分册）。

冷库出库页 / cold_board 必须把容量与占用同屏如实对账：
满位时 available_slots=0、is_full=True，禁止把满位映成「可入架」假绿。
入架写口（drum_flow）与占用对账（cold_flow）分属不同服务，
本测只盯对账口径，不靠写口兜底。
"""
from __future__ import annotations

import app as app_mod
from backend import cold_flow, store

COLD_CAPACITY_KEY = "cold_capacity_slots"


def _conn():
    return app_mod.db()


def _board() -> dict:
    return cold_flow.cold_board(_conn())


def _sealed_drum(drum_code: str, fill_code: str) -> int:
    from backend import drum_flow, extract_flow, humid_stub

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
    return drum["id"]


def test_board_exposes_capacity_and_occupancy_together(client):
    cold_flow.set_capacity(_conn(), 4, actor="keeper")
    board = _board()
    # 容量与占用同屏：四个关键字段缺一不可
    for key in ("capacity_slots", "occupied_slots", "available_slots", "is_full"):
        assert key in board, f"对账缺少同屏字段 {key}"
    assert board["capacity_slots"] == 4
    assert board["occupied_slots"] == 0
    assert board["available_slots"] == 4
    assert board["is_full"] is False


def test_full_board_is_honest_red_not_fake_green(client, auth):
    conn = _conn()
    cold_flow.set_capacity(conn, 2, actor="keeper")
    drum_a = _sealed_drum("D-MG-A", "F-MG-A")
    drum_b = _sealed_drum("D-MG-B", "F-MG-B")

    from backend import drum_flow

    # 直接以服务层占满两个冷位
    drum_flow.place_cold(conn, drum_a, "C-MG-01", None, "keeper")
    drum_flow.place_cold(conn, drum_b, "C-MG-02", None, "keeper")

    board = _board()
    assert board["capacity_slots"] == 2
    assert board["occupied_slots"] == 2
    # 满位必须如实：零空位、is_full 为真，绝不报「可入架」
    assert board["available_slots"] == 0
    assert board["is_full"] is True

    # 前端冷库页消费的 dashboard 聚合节点必须与对账口径完全一致，不得自相矛盾
    dash = client.get("/api/dashboard", headers=auth).json()["cold"]
    for key in ("capacity_slots", "occupied_slots", "available_slots", "is_full"):
        assert dash[key] == board[key], "dashboard 冷库节点把满位映成可入架假绿"


def test_dashboard_cold_node_matches_board(client, auth):
    conn = _conn()
    cold_flow.set_capacity(conn, 3, actor="keeper")
    drum_a = _sealed_drum("D-DASH-A", "F-DASH-A")
    from backend import drum_flow

    drum_flow.place_cold(conn, drum_a, "C-DASH-01", None, "keeper")

    dash = client.get("/api/dashboard", headers=auth).json()["cold"]
    board = _board()
    for key in ("capacity_slots", "occupied_slots", "available_slots", "is_full"):
        assert dash[key] == board[key], "dashboard 冷库节点与对账口径错位（假绿隐患）"
    assert dash["is_full"] is False
    assert dash["available_slots"] == 2


def test_capacity_cannot_be_set_below_current_occupancy(client):
    conn = _conn()
    cold_flow.set_capacity(conn, 2, actor="keeper")
    drum_a = _sealed_drum("D-CAP-A", "F-CAP-A")
    drum_b = _sealed_drum("D-CAP-B", "F-CAP-B")
    from backend import drum_flow

    drum_flow.place_cold(conn, drum_a, "C-CAP-01", None, "keeper")
    drum_flow.place_cold(conn, drum_b, "C-CAP-02", None, "keeper")

    raised = False
    try:
        cold_flow.set_capacity(conn, 1, actor="keeper")
    except Exception as exc:
        raised = True
        assert "占用" in str(exc) or "容量" in str(exc)
    assert raised, "容量不得压到当前占用之下，否则制造满位假账"
    assert _board()["capacity_slots"] == 2

"""冷位与出库扣余。"""
from __future__ import annotations

from datetime import datetime, timezone

from backend import store
from backend.mutex import acquire, release, require_holder
from backend.policy import PolicyError, assert_formal_ticket

# 冷库默认容量（货位数）。未显式配置时按此兜底，绝不把满位映成可入架。
DEFAULT_COLD_CAPACITY = 12
SETTING_ROW_ID = 1


def ensure_settings(conn) -> dict:
    """确保冷库容量配置存在，返回该行。"""
    row = store.fetchone(conn, "SELECT * FROM cold_settings WHERE id=?", (SETTING_ROW_ID,))
    if row is None:
        conn.execute(
            "INSERT INTO cold_settings(id, capacity_slots) VALUES (?,?)",
            (SETTING_ROW_ID, DEFAULT_COLD_CAPACITY),
        )
        conn.commit()
        row = store.fetchone(
            conn, "SELECT * FROM cold_settings WHERE id=?", (SETTING_ROW_ID,)
        )
    return row


def get_capacity(conn) -> int:
    return int(ensure_settings(conn)["capacity_slots"])


def occupied_slots(conn) -> int:
    """正式占用货位数：以入架关系 cold_placements 的去重冷位为准（真相源）。"""
    row = store.fetchone(
        conn, "SELECT COUNT(DISTINCT slot_code) AS n FROM cold_placements"
    )
    return int(row["n"]) if row else 0


def assert_slot_available(conn, slot_code: str) -> None:
    """满位禁入架 + 冷位占用禁重；不通过即抛策略错误，且此前未写任何正式行。"""
    capacity = get_capacity(conn)
    used = occupied_slots(conn)
    if used >= capacity:
        raise PolicyError(f"冷库货位已满（占用 {used}/{capacity}），禁止入架")
    hit = store.fetchone(
        conn, "SELECT id FROM cold_placements WHERE slot_code=? LIMIT 1", (slot_code,)
    )
    if hit is not None:
        raise PolicyError(f"冷位 {slot_code} 已被占用，禁止重复入架")


def set_capacity(conn, capacity_slots: int, *, actor: str) -> dict:
    """调整冷库容量；禁止把容量压到当前占用之下而制造满位假账。"""
    if isinstance(capacity_slots, bool) or not isinstance(capacity_slots, int):
        raise PolicyError("冷库容量须为整数")
    if capacity_slots <= 0:
        raise PolicyError("冷库容量须为正整数")
    used = occupied_slots(conn)
    if capacity_slots < used:
        raise PolicyError(
            f"新容量 {capacity_slots} 低于当前占用 {used}，禁止压容量制造满位假账"
        )
    ensure_settings(conn)
    conn.execute(
        "UPDATE cold_settings SET capacity_slots=? WHERE id=?",
        (capacity_slots, SETTING_ROW_ID),
    )
    store.write_journal(
        conn,
        actor,
        "cold.capacity",
        "cold_settings:1",
        {"capacity_slots": capacity_slots, "occupied_slots": used},
    )
    conn.commit()
    return cold_board(conn)


def list_placements(conn) -> list[dict]:
    return store.fetchall(
        conn,
        """
        SELECT p.*, d.drum_code, d.residual_kg
        FROM cold_placements p
        JOIN drum_units d ON d.id=p.drum_id
        ORDER BY p.id DESC
        """,
    )


def list_cuts(conn) -> list[dict]:
    return store.fetchall(
        conn,
        """
        SELECT c.*, d.drum_code, g.ticket_code, g.grade
        FROM outbound_cuts c
        JOIN drum_units d ON d.id=c.drum_id
        JOIN grade_tickets g ON g.id=c.ticket_id
        ORDER BY c.id DESC
        """,
    )


def get_cut(conn, cut_id: int) -> dict | None:
    return store.fetchone(
        conn,
        """
        SELECT c.*, d.drum_code, g.ticket_code, g.grade, g.status AS ticket_status
        FROM outbound_cuts c
        JOIN drum_units d ON d.id=c.drum_id
        JOIN grade_tickets g ON g.id=c.ticket_id
        WHERE c.id=?
        """,
        (cut_id,),
    )


def outbound_cut(
    conn,
    *,
    cut_code: str,
    drum_id: int,
    ticket_id: int,
    kg_out: float,
    actor: str,
) -> dict:
    drum = store.fetchone(conn, "SELECT * FROM drum_units WHERE id=?", (drum_id,))
    if not drum:
        raise LookupError("蜜桶不存在")
    ticket = store.fetchone(conn, "SELECT * FROM grade_tickets WHERE id=?", (ticket_id,))
    if not ticket:
        raise LookupError("定级证不存在")
    assert_formal_ticket(ticket)
    if ticket["grade"] == "等外":
        raise PolicyError("等外定级证禁止出库扣余")

    fill = store.fetchone(conn, "SELECT * FROM drum_fills WHERE id=?", (ticket["fill_id"],))
    if not fill or fill["drum_id"] != drum_id:
        raise PolicyError("定级证与蜜桶不匹配")
    if not fill["sealed"]:
        raise PolicyError("桶批未封存，禁止扣余")

    if float(kg_out) <= 0:
        raise PolicyError("扣余公斤须为正")
    if float(kg_out) > float(drum["residual_kg"]) + 1e-9:
        raise PolicyError("扣余超过桶内余量")

    lock_name = f"drum:{drum_id}"
    acquire(conn, lock_name, actor)
    try:
        require_holder(conn, lock_name, actor)
        now = datetime.now(timezone.utc).isoformat()
        new_residual = float(drum["residual_kg"]) - float(kg_out)
        status = "空桶" if new_residual <= 1e-9 else "有蜜"
        conn.execute(
            "UPDATE drum_units SET residual_kg=?, status=?, updated_at=? WHERE id=?",
            (max(0.0, new_residual), status, now, drum_id),
        )
        cur = conn.execute(
            """INSERT INTO outbound_cuts(cut_code, drum_id, ticket_id, kg_out, created_at, operator)
               VALUES (?,?,?,?,?,?)""",
            (cut_code, drum_id, ticket_id, kg_out, now, actor),
        )
        cid = cur.lastrowid
        store.write_journal(
            conn,
            actor,
            "outbound.cut",
            f"cut:{cid}",
            {"kg_out": kg_out, "residual": new_residual},
        )
        conn.commit()
    finally:
        release(conn, lock_name, actor)
    return get_cut(conn, cid)


def cold_board(conn) -> dict:
    placements = list_placements(conn)
    cuts = list_cuts(conn)
    drums = store.fetchall(conn, "SELECT * FROM drum_units")
    slotted = sum(1 for d in drums if d.get("cold_slot"))
    # 占用以正式入架关系去重冷位为准，与桶标记互为对账，杜绝假绿。
    occupied = occupied_slots(conn)
    capacity = get_capacity(conn)
    available = max(0, capacity - occupied)
    return {
        "placement_count": len(placements),
        "cut_count": len(cuts),
        "slotted_drums": slotted,
        "residual_kg_total": round(sum(float(d["residual_kg"]) for d in drums), 2),
        # 容量与占用同屏：满位如实报红，不映成可入架假绿
        "capacity_slots": capacity,
        "occupied_slots": occupied,
        "available_slots": available,
        "is_full": occupied >= capacity,
    }

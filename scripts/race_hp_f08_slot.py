#!/usr/bin/env python3
"""hivepress-08 · 并发双请求脚本（满位入架令牌争用）。

起一个真实 uvicorn 进程（独立临时库，与开发库隔离），把冷库压到只剩一个空位，
随后两个真实 HTTP 请求并发争夺同一入架令牌 cold:place。

验收：
- 恰一请求成功、一请求落败（409 争用 或 400 满位）；
- 正式入架关系 cold_placements 仅净增 1；
- 占用计数仅净增 1，冷库转为满位；败方桶 cold_slot 不被改写。

用法：
    python scripts/race_hp_f08_slot.py
退出码 0 表示争用安全，非 0 表示出现脏增/双成功等事故。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_ready(base: str, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            httpx.get(base + "/api/meta", timeout=1.0)
            return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError("服务未在预期时间内就绪")


def _login(base: str) -> dict[str, str]:
    r = httpx.post(
        base + "/api/login",
        json={"login_name": "keeper", "password": "hive-demo"},
        timeout=5.0,
    )
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _prep_sealed_drum(base: str, headers: dict, drum_code: str, fill_code: str) -> int:
    """走完整主链路造一只已封存桶批的蜜桶，返回 drum_id。"""
    httpx.patch(
        base + "/api/stubs/humid",
        headers=headers,
        json={"linked": True, "last_rh": 52},
        timeout=5.0,
    ).raise_for_status()
    # colony 2 种子已锁
    supers = httpx.get(base + "/api/supers?colony_id=2", headers=headers, timeout=5.0).json()
    session = httpx.post(
        base + "/api/sessions",
        headers=headers,
        json={
            "session_code": f"EX-{drum_code}",
            "colony_id": 2,
            "super_ids": [supers[0]["id"]],
            "note": "",
        },
        timeout=5.0,
    )
    session.raise_for_status()
    sid = session.json()["id"]
    httpx.post(f"{base}/api/sessions/{sid}/close", headers=headers, timeout=5.0).raise_for_status()
    drum = httpx.post(
        base + "/api/drums",
        headers=headers,
        json={"drum_code": drum_code, "capacity_kg": 200.0},
        timeout=5.0,
    )
    drum.raise_for_status()
    did = drum.json()["id"]
    fill = httpx.post(
        base + "/api/fills",
        headers=headers,
        json={
            "fill_code": fill_code,
            "session_id": sid,
            "drum_id": did,
            "kg_filled": 30.0,
            "as_shadow": False,
        },
        timeout=5.0,
    )
    fill.raise_for_status()
    fid = fill.json()["id"]
    httpx.post(f"{base}/api/fills/{fid}/seal", headers=headers, timeout=5.0).raise_for_status()
    return did, fid


def main() -> int:
    workdir = tempfile.mkdtemp(prefix="hp_f08_race_")
    db_path = Path(workdir) / "race.db"
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = dict(os.environ, HIVEPRESS_DB=str(db_path))

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        _wait_ready(base)
        headers = _login(base)

        # 容量 2，先占 1，仅剩一个空位
        cap = httpx.post(
            base + "/api/cold/capacity",
            headers=headers,
            json={"capacity_slots": 2},
            timeout=5.0,
        )
        cap.raise_for_status()
        holder_drum, holder_fill = _prep_sealed_drum(base, headers, "D-RACE-H", "F-RACE-H")
        first = httpx.post(
            base + "/api/cold/place",
            headers=headers,
            json={"drum_id": holder_drum, "slot_code": "C-RACE-00", "fill_id": holder_fill},
            timeout=5.0,
        )
        first.raise_for_status()

        drum_a, fill_a = _prep_sealed_drum(base, headers, "D-RACE-A", "F-RACE-A")
        drum_b, fill_b = _prep_sealed_drum(base, headers, "D-RACE-B", "F-RACE-B")

        before = httpx.get(base + "/api/cold/placements", headers=headers, timeout=5.0).json()
        before_board = httpx.get(base + "/api/dashboard", headers=headers, timeout=5.0).json()["cold"]
        assert before_board["available_slots"] == 1, before_board

        barrier = threading.Barrier(2)
        outcomes: list[dict] = []
        lock = threading.Lock()

        def contender(drum_id: int, fill_id: int, slot: str) -> None:
            barrier.wait()
            try:
                r = httpx.post(
                    base + "/api/cold/place",
                    headers=headers,
                    json={"drum_id": drum_id, "slot_code": slot, "fill_id": fill_id},
                    timeout=10.0,
                )
                record = {"status": r.status_code, "detail": r.json().get("detail", "")}
            except Exception as exc:  # pragma: no cover
                record = {"status": -1, "detail": repr(exc)}
            with lock:
                outcomes.append(record)

        t1 = threading.Thread(target=contender, args=(drum_a, fill_a, "C-RACE-A"))
        t2 = threading.Thread(target=contender, args=(drum_b, fill_b, "C-RACE-B"))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        after = httpx.get(base + "/api/cold/placements", headers=headers, timeout=5.0).json()
        after_board = httpx.get(base + "/api/dashboard", headers=headers, timeout=5.0).json()["cold"]
        drums = {d["id"]: d for d in httpx.get(base + "/api/drums", headers=headers, timeout=5.0).json()}

        statuses = sorted(o["status"] for o in outcomes)
        print("并发结果：", json.dumps(outcomes, ensure_ascii=False))
        print("入架关系：before =", len(before), " after =", len(after))
        print("占用对账：", json.dumps(after_board, ensure_ascii=False))
        print("败方桶 cold_slot：", drums[drum_b]["cold_slot"] or "(空)")

        problems: list[str] = []
        # 恰一胜（200）一败（409 争用或 400 满位）
        if statuses != [200, 400] and statuses != [200, 409]:
            problems.append(f"应恰一胜一败，实际状态码 {statuses}")
        if len(after) != len(before) + 1:
            problems.append("正式入架关系净增不为 1（存在脏增）")
        if after_board["occupied_slots"] != before_board["occupied_slots"] + 1:
            problems.append("占用计数净增不为 1（败方抬高了占用）")
        if not after_board["is_full"] or after_board["available_slots"] != 0:
            problems.append("争用结束后冷库应为满位且零空位")
        if drums[drum_b]["cold_slot"]:
            # 若 A 为胜方则 B 必为空；若 B 胜则检查 A
            if drums[drum_a]["cold_slot"] and drums[drum_b]["cold_slot"]:
                problems.append("败方桶 cold_slot 被改写（占用脏增）")

        if problems:
            print("\n[FAIL] 满位入架争用存在事故：")
            for p in problems:
                print("  -", p)
            return 1
        print("\n[PASS] 满位入架令牌争用安全：恰一胜一败，败方零脏增，占用与容量同屏一致。")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())

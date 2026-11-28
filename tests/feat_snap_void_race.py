"""voteseal-09 红测丙：并发双请求争「快照作废互斥」。

争用段独立。两路 void 并发时必须经资源锁串行化：
- 无引用快照：恰一方成功（200→void），败方禁止标成功，只记争用（409 + 争用痕），
  正式快照终态唯一、正式区败方零增；
- 有引用快照：双方一律拒写，正式快照保持 frozen。
双路压测入口固定为 race_snap_void。
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

dbmod.DB_PATH = ROOT / "data" / "test_feat_snap_void_race.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()

from app import app  # noqa: E402

pytestmark = pytest.mark.执行壬口


@pytest.fixture(scope="module")
def client():
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def _headers(client, username="admin", password="admin123"):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _fresh_frozen_snapshot(client, h, referenced: bool = False):
    stamp = f"{int(time.time() * 1000)}-{os.urandom(2).hex()}"
    sid = client.post(
        "/api/snapshots",
        headers=h,
        json={
            "code": f"SNAP-RC-{stamp}",
            "council_id": 1,
            "block_label": "block-race",
            "note": "争用红测",
        },
    ).json()["id"]
    client.post(f"/api/snapshots/{sid}/freeze", headers=h)
    pid = None
    if referenced:
        pid = client.post(
            "/api/proposals",
            headers=h,
            json={
                "code": f"PROP-RC-{stamp}",
                "council_id": 1,
                "title": "争用引用提案",
                "body": "互斥闸压测",
                "calldata_digest": "cd_race",
            },
        ).json()["id"]
        r = client.post(
            f"/api/proposals/{pid}/publish",
            headers=h,
            json={"snapshot_id": sid, "voting_secs": 3600},
        )
        assert r.status_code == 200
    return sid, pid


def race_snap_void(client, sid: int) -> list[dict]:
    """双路压测：两个线程在同一屏障后并发打同一快照的 void。"""
    barrier = threading.Barrier(2)
    results: list[dict] = []

    def _call(holder: str):
        h = _headers(client, holder, f"{holder}123")
        barrier.wait()
        r = client.post(f"/api/snapshots/{sid}/void", headers=h)
        results.append({"holder": holder, "status": r.status_code, "body": r.text})

    t1 = threading.Thread(target=_call, args=("admin",))
    t2 = threading.Thread(target=_call, args=("guardian",))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert len(results) == 2, "双路压测必须两路都返回"
    return results


def test_concurrent_void_unreferenced_snapshot_single_winner(client):
    """失败测盯：两路无锁双成 → 现网无锁时两路都 200，且无争用痕。"""
    h = _headers(client)
    sid, _ = _fresh_frozen_snapshot(client, h, referenced=False)

    results = race_snap_void(client, sid)
    statuses = sorted(x["status"] for x in results)
    assert statuses == [200, 409], f"互斥下须唯一胜者，实际 {statuses}"

    snap = client.get(f"/api/snapshots/{sid}", headers=h).json()
    assert snap["status"] == "void", "胜者落正式作废，终态唯一"

    winner = next(x for x in results if x["status"] == 200)
    loser = next(x for x in results if x["status"] == 409)
    assert "争用" in loser["body"], "败方只记争用，禁止标成功"

    audits = client.get("/api/audit?limit=500", headers=h).json()
    contention = [
        x for x in audits
        if x["action"] == "snapshot.void.contention" and x["target"] == snap["code"]
    ]
    assert contention, "败方须留 snapshot.void.contention 争用痕"
    void_ok = [x for x in audits if x["action"] == "snapshot.void" and x["target"] == snap["code"]]
    assert len(void_ok) == 1, "正式区成功作废只准一笔，败方零增"

    locks = client.get("/api/locks", headers=h).json()
    assert not any(x["resource_key"] == f"snapshot:{sid}" for x in locks), "事务结束锁须释放"


def test_concurrent_void_referenced_snapshot_both_rejected(client):
    """双路压测引用闸：两路并发作废已引用快照，双双拒写，正式态 frozen 零改。"""
    h = _headers(client)
    sid, pid = _fresh_frozen_snapshot(client, h, referenced=True)

    results = race_snap_void(client, sid)
    assert sorted(x["status"] for x in results) == [409, 409], (
        f"引用闸下两路都须拒写，实际 {[x['status'] for x in results]}"
    )
    snap = client.get(f"/api/snapshots/{sid}", headers=h).json()
    assert snap["status"] == "frozen", "并发拒写后正式快照保持 frozen"
    assert snap["void_blocked"] is True

    audits = client.get("/api/audit?limit=500", headers=h).json()
    rejected = [
        x for x in audits
        if x["action"] == "snapshot.void.rejected"
        and x["target"] == snap["code"]
        and str(pid) in x["detail"]
    ]
    assert len(rejected) == 2, "两路拒写各留一痕，且都附引用提案清册"
    void_ok = [x for x in audits if x["action"] == "snapshot.void" and x["target"] == snap["code"]]
    assert not void_ok, "正式区败方零增，不得有成功作废记录"

"""voteseal-09 红测甲：已被非草稿/非取消提案引用的快照，void 必须整笔拒写。

执行壬口专文：引用禁作废与快照态须互锁。
甲路径口径——有引用则 void 整笔拒写，正式快照状态零改、保持 frozen，
拒写须留痕（审计可见快照号与引用提案清册），不得只改页角标糊弄。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

dbmod.DB_PATH = ROOT / "data" / "test_feat_snap_void_write.db"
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


def _fresh_voting_snapshot(client, h) -> tuple[int, int, str]:
    """新建 frozen 快照并挂到一个 voting 提案上，返回 (snapshot_id, proposal_id, snap_code)。"""
    code = f"SNAP-W-{int(time.time() * 1000)}-{os.urandom(2).hex()}"
    r = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": code, "council_id": 1, "block_label": "block-void-write", "note": "甲路径红测"},
    )
    assert r.status_code == 200, r.text
    sid = r.json()["id"]
    r = client.post(f"/api/snapshots/{sid}/freeze", headers=h)
    assert r.status_code == 200, r.text
    pcode = f"PROP-W-{int(time.time() * 1000)}-{os.urandom(2).hex()}"
    r = client.post(
        "/api/proposals",
        headers=h,
        json={
            "code": pcode,
            "council_id": 1,
            "title": "引用快照的投票提案",
            "body": "引用禁作废甲路径",
            "calldata_digest": "cd_void_write",
        },
    )
    assert r.status_code == 200, r.text
    pid = r.json()["id"]
    r = client.post(
        f"/api/proposals/{pid}/publish",
        headers=h,
        json={"snapshot_id": sid, "voting_secs": 3600},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "voting"
    return sid, pid, code


def test_void_referenced_snapshot_is_rejected(client):
    """复现链起笔：已引用快照仍 void → 必须 409 拒写，不得出现 200 假绿。"""
    h = _headers(client)
    sid, pid, code = _fresh_voting_snapshot(client, h)

    r = client.post(f"/api/snapshots/{sid}/void", headers=h)
    assert r.status_code == 409, f"引用中的快照作废必须拒写，实际 {r.status_code}: {r.text}"
    assert "引用" in r.json()["detail"]


def test_official_snapshot_remains_frozen_after_rejected_void(client):
    """失败测甲盯：void 被拒后正式快照仍是 frozen，正式状态零改。"""
    h = _headers(client)
    sid, pid, code = _fresh_voting_snapshot(client, h)
    client.post(f"/api/snapshots/{sid}/void", headers=h)

    r = client.get(f"/api/snapshots/{sid}", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "frozen", "拒写后正式快照状态零改，必须保持 frozen"
    assert body["code"] == code


def test_rejected_void_leaves_audit_trail_with_references(client):
    """作废企图须留拒写痕：审计写清快照号与引用提案清单（交班附引用提案清册）。"""
    h = _headers(client)
    sid, pid, code = _fresh_voting_snapshot(client, h)
    rejected = client.post(f"/api/snapshots/{sid}/void", headers=h)
    assert rejected.status_code == 409

    r = client.get("/api/audit?limit=500", headers=h)
    assert r.status_code == 200
    logs = r.json()
    hits = [
        x
        for x in logs
        if x["action"] == "snapshot.void.rejected" and x["target"] == code
    ]
    assert hits, "拒写必须留痕 snapshot.void.rejected，且 target 为快照号"
    detail = hits[0]["detail"]
    assert str(sid) in detail, "拒写痕须含快照 ID"
    assert str(pid) in detail, "拒写痕须附引用提案清单（提案 ID）"


def test_snapshot_detail_exposes_reference_registry(client):
    """票权台要求引用检查与作废闸同核：快照详情须带引用提案清册。"""
    h = _headers(client)
    sid, pid, code = _fresh_voting_snapshot(client, h)

    r = client.get(f"/api/snapshots/{sid}", headers=h)
    body = r.json()
    assert "references" in body, "快照详情须返回引用提案清册，供作废闸与票权台同核"
    refs = body["references"]
    assert isinstance(refs, list)
    assert any(x["proposal_id"] == pid and x["status"] == "voting" for x in refs), (
        "清册须含正在引用的非草稿/非取消提案"
    )
    assert body["void_blocked"] is True, "存在引用时 void_blocked 须为真，前端禁止只做角标动画"


def test_unreferenced_frozen_snapshot_can_still_void(client):
    """闸口只拦引用：无任何引用的 frozen 快照作废仍应成功，证明不是单点硬禁。"""
    h = _headers(client)
    code = f"SNAP-U-{int(time.time() * 1000)}-{os.urandom(2).hex()}"
    r = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": code, "council_id": 1, "block_label": "block-unref", "note": "无引用"},
    )
    sid = r.json()["id"]
    client.post(f"/api/snapshots/{sid}/freeze", headers=h)

    r = client.post(f"/api/snapshots/{sid}/void", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "void"

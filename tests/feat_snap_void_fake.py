"""voteseal-09 红测乙：提案页不得把影子作废当成票权已清（假绿）。

执行正确性口径只走甲路径——void 意图对已引用快照整笔拒写，正式快照零改。
本卷不启用任何影子作废草案：提案页读到的快照态必须仍是 frozen，
票权台按原快照计票，任何「作废」叙事只能是正式区的拒写痕。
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

dbmod.DB_PATH = ROOT / "data" / "test_feat_snap_void_fake.db"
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
    code = f"SNAP-FK-{int(time.time() * 1000)}-{os.urandom(2).hex()}"
    r = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": code, "council_id": 1, "block_label": "block-fake-green", "note": "乙红测"},
    )
    sid = r.json()["id"]
    client.post(f"/api/snapshots/{sid}/freeze", headers=h)
    pcode = f"PROP-FK-{int(time.time() * 1000)}-{os.urandom(2).hex()}"
    pid = client.post(
        "/api/proposals",
        headers=h,
        json={
            "code": pcode,
            "council_id": 1,
            "title": "防假绿引用提案",
            "body": "影子作废不得清票权",
            "calldata_digest": "cd_fake",
        },
    ).json()["id"]
    r = client.post(
        f"/api/proposals/{pid}/publish",
        headers=h,
        json={"snapshot_id": sid, "voting_secs": 3600},
    )
    assert r.status_code == 200
    return sid, pid, code


def test_proposal_page_still_reads_frozen_snapshot_after_void_attempt(client):
    """失败测乙盯：提案页把影子作废当成票权已清 → 提案详情的快照态必须仍 frozen。"""
    h = _headers(client)
    sid, pid, code = _fresh_voting_snapshot(client, h)
    rejected = client.post(f"/api/snapshots/{sid}/void", headers=h)
    assert rejected.status_code == 409

    r = client.get(f"/api/proposals/{pid}", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["snapshot_id"] == sid
    assert body["snapshot_status"] == "frozen", (
        "提案页必须回读正式快照态；拒写后仍是 frozen，禁止展示任何影子作废态"
    )
    assert body["snapshot_void_blocked"] is True, "提案页须明示引用闸生效，而非静默假绿"


def test_ballot_power_survives_rejected_void(client):
    """票权台：拒写后按原快照计票，票权不消失、历史票面可复核。"""
    h = _headers(client)
    sid, pid, code = _fresh_voting_snapshot(client, h)
    client.post(f"/api/snapshots/{sid}/void", headers=h)

    row = client.get(f"/api/snapshots/{sid}", headers=h).json()["rows"][0]
    voter, power = row["address"], row["power"]
    bcode = f"BAL-FK-{int(time.time() * 1000)}-{os.urandom(2).hex()}"
    r = client.post(
        "/api/ballots",
        headers=h,
        json={"code": bcode, "proposal_id": pid, "voter": voter, "choice": "yes"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["power"] == power, "票权台仍按正式 frozen 快照计票，票权不得被作废意图清零"

    prop = client.get(f"/api/proposals/{pid}", headers=h).json()
    assert prop["yes_power"] == power
    assert prop["snapshot_status"] == "frozen"


def test_no_shadow_void_state_leaks_into_official_zone(client):
    """正式区不得出现任何影子作废痕迹：快照正式状态与正式区审计均干净。"""
    h = _headers(client)
    sid, pid, code = _fresh_voting_snapshot(client, h)
    client.post(f"/api/snapshots/{sid}/void", headers=h)

    snap = client.get(f"/api/snapshots/{sid}", headers=h).json()
    assert snap["status"] == "frozen"
    # 正式快照载荷不得携带 shadow/pending 类作废字段
    assert not any("shadow" in k.lower() or "pending_void" in k.lower() for k in snap.keys()), (
        "甲路径不启用影子作废草案，正式区禁止出现影子字段"
    )

    audits = client.get("/api/audit?limit=500", headers=h).json()
    shadow_hits = [
        x for x in audits if x["target"] == code and "shadow" in x["action"].lower()
    ]
    assert not shadow_hits, "正式审计区禁止落影子作废记录"
    rejected_hits = [x for x in audits if x["target"] == code and x["action"] == "snapshot.void.rejected"]
    assert rejected_hits, "只允许正式区拒写痕，不允许影子态冒充"


def test_reference_registry_marks_void_blocked_on_proposal_and_snapshot(client):
    """引用关系与快照状态跨表核销：快照页与提案页对同一引用结论一致。"""
    h = _headers(client)
    sid, pid, code = _fresh_voting_snapshot(client, h)
    client.post(f"/api/snapshots/{sid}/void", headers=h)

    snap = client.get(f"/api/snapshots/{sid}", headers=h).json()
    assert snap["void_blocked"] is True
    ref_ids = [x["proposal_id"] for x in snap["references"]]
    assert pid in ref_ids

    prop = client.get(f"/api/proposals/{pid}", headers=h).json()
    assert prop["snapshot_void_blocked"] is True
    assert prop["snapshot_status"] == "frozen"

"""投票权快照。"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list
from locks import release, try_acquire
from policies import assert_council_active, assert_snapshot_status

router = APIRouter(prefix="/api/snapshots", tags=["snapshots"])

# 闸口规则：处于这些状态之外的提案引用，都构成作废禁令（草稿/取消不占引用）
BLOCKING_REF_STATES = ("draft", "cancelled")


class SnapshotIn(BaseModel):
    code: str
    council_id: int
    block_label: str
    note: str = ""


def _reference_registry(conn, snapshot_id: int) -> list[dict]:
    """引用提案清册：票权台引用检查与作废闸同核的唯一口径。"""
    rows = conn.execute(
        "SELECT id AS proposal_id, code, status FROM proposals "
        "WHERE snapshot_id=? ORDER BY id",
        (snapshot_id,),
    ).fetchall()
    return rows_to_list(rows)


def _blocking_refs(conn, snapshot_id: int) -> list[dict]:
    """非草稿/非取消的有效引用——存在即禁止作废。"""
    return [
        r
        for r in _reference_registry(conn, snapshot_id)
        if r["status"] not in BLOCKING_REF_STATES
    ]


@router.get("")
def list_snapshots(user=Depends(current_user)):
    with connect() as conn:
        rows = conn.execute(
            "SELECT s.*, EXISTS("
            "SELECT 1 FROM proposals p WHERE p.snapshot_id=s.id "
            "AND p.status NOT IN ('draft','cancelled')"
            ") AS void_blocked FROM power_snapshots s ORDER BY s.id DESC"
        ).fetchall()
        data = rows_to_list(rows)
        for r in data:
            r["void_blocked"] = bool(r["void_blocked"])
        return data


@router.get("/{snapshot_id}")
def get_snapshot(snapshot_id: int, user=Depends(current_user)):
    with connect() as conn:
        snap = conn.execute("SELECT * FROM power_snapshots WHERE id=?", (snapshot_id,)).fetchone()
        if not snap:
            raise HTTPException(404, "快照不存在")
        rows = rows_to_list(
            conn.execute(
                "SELECT * FROM snapshot_rows WHERE snapshot_id=? ORDER BY power DESC",
                (snapshot_id,),
            ).fetchall()
        )
        data = row_to_dict(snap)
        data["rows"] = rows
        # 引用关系与快照状态同核返回，跨表核销账实
        refs = _reference_registry(conn, snapshot_id)
        data["references"] = refs
        data["void_blocked"] = any(r["status"] not in BLOCKING_REF_STATES for r in refs)
        return data


@router.post("")
def create_draft(body: SnapshotIn, user=Depends(require_roles("admin", "delegate"))):
    with connect() as conn:
        council = conn.execute("SELECT * FROM councils WHERE id=?", (body.council_id,)).fetchone()
        assert_council_active(council)
        if conn.execute("SELECT 1 FROM power_snapshots WHERE code=?", (body.code,)).fetchone():
            raise HTTPException(409, "快照编号已存在")
        cur = conn.execute(
            "INSERT INTO power_snapshots(code,council_id,block_label,status,total_power,created_at,note) "
            "VALUES(?,?,?,?,?,?,?)",
            (body.code, body.council_id, body.block_label, "draft", 0, time.time(), body.note),
        )
        sid = cur.lastrowid
        total = 0.0
        for d in conn.execute("SELECT * FROM delegates WHERE status='active'").fetchall():
            conn.execute(
                "INSERT INTO snapshot_rows(snapshot_id,address,power) VALUES(?,?,?)",
                (sid, d["address"], d["voting_power"]),
            )
            total += float(d["voting_power"])
        conn.execute("UPDATE power_snapshots SET total_power=? WHERE id=?", (total, sid))
        audit(conn, user["username"], "snapshot.draft", body.code, body.block_label)
        conn.commit()
        return get_snapshot(sid, user)


@router.post("/{snapshot_id}/freeze")
def freeze_snapshot(snapshot_id: int, user=Depends(require_roles("admin"))):
    key = f"snapshot:{snapshot_id}"
    with connect() as conn:
        if not try_acquire(conn, key, user["username"], "freeze-snapshot"):
            raise HTTPException(409, "快照争用中")
        try:
            snap = conn.execute("SELECT * FROM power_snapshots WHERE id=?", (snapshot_id,)).fetchone()
            assert_snapshot_status(snap, "draft")
            # 正式路径：同事务冻结
            conn.execute(
                "UPDATE power_snapshots SET status='frozen', frozen_at=? WHERE id=?",
                (time.time(), snapshot_id),
            )
            audit(conn, user["username"], "snapshot.freeze", snap["code"], "正式冻结")
            conn.commit()
        finally:
            release(conn, key, user["username"])
            conn.commit()
        return get_snapshot(snapshot_id, user)


@router.post("/{snapshot_id}/void")
def void_snapshot(snapshot_id: int, user=Depends(require_roles("admin", "guardian"))):
    # 甲路径（唯一口径）：作废整笔走资源锁串行化；
    # 引用检查与快照状态在同一锁/事务内双写，引用存在即整笔拒写、正式区零改。
    key = f"snapshot:{snapshot_id}"
    with connect() as conn:
        if not try_acquire(conn, key, user["username"], "void-snapshot"):
            holder = conn.execute(
                "SELECT holder FROM resource_locks WHERE resource_key=?", (key,)
            ).fetchone()
            holder_name = holder["holder"] if holder else "unknown"
            # 争用败方：禁止标成功，只记争用（独立留痕，不写正式状态）
            audit(
                conn,
                user["username"],
                "snapshot.void.contention",
                f"snapshot:{snapshot_id}",
                f"snapshot_id={snapshot_id};holder={holder_name}",
            )
            conn.commit()
            raise HTTPException(409, f"快照作废争用中，持有方：{holder_name}")
        try:
            # 状态闸与引用闸全部在锁内判定：并发败方一律走争用返回，
            # 不会在胜者提交后以「状态不允许」冒充成功或漏记争用痕。
            snap = conn.execute(
                "SELECT * FROM power_snapshots WHERE id=?", (snapshot_id,)
            ).fetchone()
            if snap is None:
                raise HTTPException(404, "快照不存在")
            if snap["status"] not in ("draft", "frozen"):
                # 并发对手已完成作废：本路为争用败方，只记争用、禁止标成功
                audit(
                    conn,
                    user["username"],
                    "snapshot.void.contention",
                    snap["code"],
                    f"snapshot_id={snapshot_id};state={snap['status']}",
                )
                conn.commit()
                raise HTTPException(409, "快照作废争用中，状态已被并发请求改写")
            # 锁内核引用清册：非草稿/非取消提案引用存在 → 整笔拒写
            refs = _blocking_refs(conn, snapshot_id)
            if refs:
                ref_list = ",".join(f"{r['proposal_id']}:{r['code']}" for r in refs)
                # 作废企图留拒写痕：快照号 + 引用提案清册，正式快照零改
                audit(
                    conn,
                    user["username"],
                    "snapshot.void.rejected",
                    snap["code"],
                    f"snapshot_id={snapshot_id};references=[{ref_list}]",
                )
                conn.commit()
                raise HTTPException(409, "快照已被提案引用，禁止作废")
            conn.execute("UPDATE power_snapshots SET status='void' WHERE id=?", (snapshot_id,))
            audit(conn, user["username"], "snapshot.void", snap["code"], "作废快照")
            conn.commit()
        finally:
            release(conn, key, user["username"])
            conn.commit()
        return get_snapshot(snapshot_id, user)

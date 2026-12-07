from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from .db import utc_now_iso


def current_month_period(now: datetime | None = None) -> str:
    """Returns current calendar month YYYY-MM in UTC+8 (matches user billing month)."""
    tz = timezone(timedelta(hours=8))
    dt = (now or datetime.now(timezone.utc)).astimezone(tz)
    return dt.strftime("%Y-%m")


def _member_base_shares(car: dict[str, Any], members: list[dict[str, Any]]) -> dict[int, float]:
    active = [m for m in members if int(m.get("active", 1)) == 1]
    if not active:
        return {}
    weighted = car.get("share_mode") == "weighted"
    total_w = sum(float(m.get("share_weight", 1.0)) if weighted else 1.0 for m in active)
    if total_w <= 0:
        return {}
    out: dict[int, float] = {}
    for m in active:
        w = float(m.get("share_weight", 1.0)) if weighted else 1.0
        out[int(m["id"])] = (w / total_w) * 100.0
    return out


def _raw_deltas(
    base_shares: dict[int, float],
    rows: list[sqlite3.Row | dict[str, Any]],
) -> tuple[dict[int, float], float, float]:
    deltas: dict[int, float] = {mid: 0.0 for mid in base_shares}
    pub_in = 0.0
    pub_claimed = 0.0

    for r in rows:
        kind = str(r["kind"])
        amt = float(r["amount_pct"])
        fid = int(r["from_member_id"]) if r["from_member_id"] is not None else None
        tid = int(r["to_member_id"]) if r["to_member_id"] is not None else None
        if kind == "transfer":
            if fid is not None and fid in deltas:
                deltas[fid] -= amt
            if tid is not None and tid in deltas:
                deltas[tid] += amt
        elif kind == "to_public":
            if fid is not None and fid in deltas:
                deltas[fid] -= amt
            pub_in += amt
        elif kind == "claim_public":
            if tid is not None and tid in deltas:
                deltas[tid] += amt
            pub_claimed += amt
    return deltas, pub_in, pub_claimed


def _aggregate_rows(
    base_shares: dict[int, float],
    rows: list[sqlite3.Row | dict[str, Any]],
) -> tuple[dict[int, dict[str, float]], float, float, float]:
    deltas, pub_in, pub_claimed = _raw_deltas(base_shares, rows)
    by_member: dict[int, dict[str, float]] = {}
    for mid, base in base_shares.items():
        d = deltas.get(mid, 0.0)
        eff = max(0.0, base + d)
        by_member[mid] = {
            "base_pct": round(base, 2),
            "delta_pct": round(d, 2),
            "effective_pct": round(eff, 2),
        }
    return by_member, round(pub_in, 2), round(pub_claimed, 2), round(max(0.0, pub_in - pub_claimed), 2)


def compute_car_quota_pool(
    conn: sqlite3.Connection,
    car: dict[str, Any],
    members: list[dict[str, Any]],
    period: str | None = None,
) -> dict[str, Any]:
    car_id = int(car["id"])
    per = period or current_month_period()
    base_shares = _member_base_shares(car, members)
    rows = conn.execute(
        """
        SELECT * FROM quota_transfers
        WHERE car_id = ? AND period = ?
        ORDER BY id DESC
        """,
        (car_id, per),
    ).fetchall()

    by_member, pub_in, pub_claimed, pub_avail = _aggregate_rows(base_shares, rows)
    name_map = {int(m["id"]): str(m["name"]) for m in members}
    transfers: list[dict[str, Any]] = []
    for r in rows[:50]:
        fid = int(r["from_member_id"]) if r["from_member_id"] is not None else None
        tid = int(r["to_member_id"]) if r["to_member_id"] is not None else None
        transfers.append(
            {
                "id": int(r["id"]),
                "car_id": car_id,
                "period": str(r["period"]),
                "kind": str(r["kind"]),
                "from_member_id": fid,
                "from_member_name": name_map.get(fid, "已移除成员") if fid is not None else None,
                "to_member_id": tid,
                "to_member_name": name_map.get(tid, "已移除成员") if tid is not None else None,
                "amount_pct": round(float(r["amount_pct"]), 2),
                "note": str(r["note"] or ""),
                "created_by": str(r["created_by"] or "member"),
                "created_at": str(r["created_at"]),
            }
        )

    return {
        "period": per,
        "public_available_pct": pub_avail,
        "public_total_in_pct": pub_in,
        "public_total_claimed_pct": pub_claimed,
        "by_member": by_member,
        "transfers": transfers,
    }


def create_transfer(
    conn: sqlite3.Connection,
    car: dict[str, Any],
    *,
    action: str,
    from_member_id: int | None,
    to_member_id: int | None,
    amount_pct: float,
    note: str = "",
    created_by: str = "member",
    period: str | None = None,
) -> dict[str, Any]:
    car_id = int(car["id"])
    per = period or current_month_period()
    amt = round(float(amount_pct), 2)
    if amt < 0.1 or amt > 100.0:
        raise ValueError("划转额度需在 0.1% ~ 100% 之间")

    members = [
        dict(r)
        for r in conn.execute("SELECT * FROM members WHERE car_id = ? ORDER BY id ASC", (car_id,)).fetchall()
    ]
    active_ids = {int(m["id"]) for m in members if int(m.get("active", 1)) == 1}
    pool = compute_car_quota_pool(conn, car, members, period=per)
    by_member = pool["by_member"]

    if action == "transfer":
        if from_member_id is None or from_member_id not in active_ids:
            raise ValueError("转出成员无效或未激活")
        if to_member_id is None or to_member_id not in active_ids:
            raise ValueError("接收成员不属于当前车队或未激活")
        if from_member_id == to_member_id:
            raise ValueError("不能划转给自己")
        avail = by_member.get(from_member_id, {}).get("effective_pct", 0.0)
        if amt > avail + 1e-6:
            raise ValueError(f"可用划转份额不足（当前剩余 {avail:.1f}%）")
    elif action == "to_public":
        if from_member_id is None or from_member_id not in active_ids:
            raise ValueError("转出成员无效或未激活")
        to_member_id = None
        avail = by_member.get(from_member_id, {}).get("effective_pct", 0.0)
        if amt > avail + 1e-6:
            raise ValueError(f"可放入公共池的份额不足（当前剩余 {avail:.1f}%）")
    elif action == "claim_public":
        from_member_id = None
        if to_member_id is None or to_member_id not in active_ids:
            raise ValueError("领取成员无效或未激活")
        pub_avail = float(pool["public_available_pct"])
        if amt > pub_avail + 1e-6:
            raise ValueError(f"公共额度池余额不足（当前仅剩 {pub_avail:.1f}%）")
    else:
        raise ValueError("不支持的划转操作类型")

    cur = conn.execute(
        """
        INSERT INTO quota_transfers(car_id, period, kind, from_member_id, to_member_id, amount_pct, note, created_by, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (car_id, per, action, from_member_id, to_member_id, amt, note.strip(), created_by, utc_now_iso()),
    )
    transfer_id = int(cur.lastrowid)
    updated = compute_car_quota_pool(conn, car, members, period=per)
    updated["transfer_id"] = transfer_id
    return updated


def delete_transfer(conn: sqlite3.Connection, car: dict[str, Any], transfer_id: int) -> dict[str, Any]:
    car_id = int(car["id"])
    row = conn.execute(
        "SELECT * FROM quota_transfers WHERE id = ? AND car_id = ?",
        (transfer_id, car_id),
    ).fetchone()
    if not row:
        raise ValueError("划转记录不存在")

    per = str(row["period"])
    members = [
        dict(r)
        for r in conn.execute("SELECT * FROM members WHERE car_id = ? ORDER BY id ASC", (car_id,)).fetchall()
    ]
    base_shares = _member_base_shares(car, members)
    remaining_rows = conn.execute(
        "SELECT * FROM quota_transfers WHERE car_id = ? AND period = ? AND id != ? ORDER BY id ASC",
        (car_id, per, transfer_id),
    ).fetchall()

    # Check raw un-clamped sums to verify no member or public pool goes negative.
    deltas, pub_in, pub_claimed = _raw_deltas(base_shares, remaining_rows)

    if pub_in - pub_claimed < -1e-6:
        raise ValueError("公共池额度已被后续领取，无法撤销该条转入记录")
    for mid, base in base_shares.items():
        if base + deltas.get(mid, 0.0) < -1e-6:
            raise ValueError("接收方已将额度继续划转或放入公共池，无法直接撤销")

    conn.execute("DELETE FROM quota_transfers WHERE id = ? AND car_id = ?", (transfer_id, car_id))
    return compute_car_quota_pool(conn, car, members, period=per)

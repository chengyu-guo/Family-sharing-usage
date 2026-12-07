from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request

from .auth import require_member
from .db import Database
from .ingest import ingest_batch, ingest_report
from .models import BatchReportPayload, MemberTransferRequest, ReportPayload
from .reconcile import compute_car_summary, compute_member_pool_view
from .transfers import create_transfer

router = APIRouter(tags=["member"])


@router.post("/report")
def post_report(
    payload: ReportPayload,
    request: Request,
    member_ctx: dict = Depends(require_member),
):
    db: Database = request.app.state.db
    with db.session() as conn:
        return ingest_report(conn, member_ctx, payload)


@router.post("/report/batch")
def post_report_batch(
    payload: BatchReportPayload,
    request: Request,
    member_ctx: dict = Depends(require_member),
):
    """Offline queue resume endpoint: ingests queued reports chronologically in one transaction."""
    db: Database = request.app.state.db
    with db.session() as conn:
        return ingest_batch(conn, member_ctx, payload.items)


@router.get("/api/me")
def get_member_self_status(
    request: Request,
    days: int = 7,
    member_ctx: dict = Depends(require_member),
):
    """Member self-service endpoint for the desktop helper app.

    Strictly returns ONLY this member's own usage/share metrics and their car's
    shared pool status — never exposes any other member's identity or usage.
    """
    db: Database = request.app.state.db
    days = max(1, min(90, days))
    with db.session() as conn:
        car_row = conn.execute("SELECT * FROM cars WHERE id = ?", (member_ctx["car_id"],)).fetchone()
        if not car_row:
            return {"ok": False}
        summary = compute_car_summary(conn, dict(car_row), days=days)
        me_id = int(member_ctx["id"])
        my_quota = compute_member_pool_view(conn, me_id, summary)

    my_card = next((m for m in summary["members"] if m["id"] == me_id), None)
    qp = summary.get("quota_pool") or {}
    carmates = [
        {"id": int(m["id"]), "name": m["name"]}
        for m in summary["members"]
        if m.get("active") and int(m["id"]) != me_id
    ]
    visible_transfers = [
        t for t in qp.get("transfers", [])
        if t.get("kind") in ("to_public", "claim_public")
        or t.get("from_member_id") == me_id
        or t.get("to_member_id") == me_id
    ]
    return {
        "ok": True,
        "car": {
            "id": summary["car"]["id"],
            "name": summary["car"]["name"],
            "tier": summary["car"]["tier"],
            "car_type": summary["car"]["car_type"],
            "heartbeat_interval_sec": summary["car"]["heartbeat_interval_sec"],
            "share_mode": summary["car"]["share_mode"],
            "active_member_count": summary["active_member_count"],
        },
        "pool_modes": summary["pool_modes"],
        "latest_quota": summary["latest_quota"],
        "me": my_card,
        "my_quota": my_quota,
        "carmates": carmates,
        "quota_pool": {
            "period": qp.get("period", ""),
            "my_base_pct": round(float(my_card["base_share"]) * 100.0, 2) if my_card else 0.0,
            "my_transfer_delta_pct": float(my_card["transfer_delta_pct"]) if my_card else 0.0,
            "my_effective_pct": round(float(my_card["expected_share"]) * 100.0, 2) if my_card else 0.0,
            "public_available_pct": float(qp.get("public_available_pct", 0.0)),
            "public_total_in_pct": float(qp.get("public_total_in_pct", 0.0)),
            "public_total_claimed_pct": float(qp.get("public_total_claimed_pct", 0.0)),
            "recent_transfers": visible_transfers,
        },
    }


@router.post("/api/me/transfers")
def post_member_transfer(
    body: MemberTransferRequest,
    request: Request,
    member_ctx: dict = Depends(require_member),
):
    """Allow an active member to transfer share to a carmate, put into public pool, or claim from public pool."""
    db: Database = request.app.state.db
    me_id = int(member_ctx["id"])
    with db.session() as conn:
        car_row = conn.execute("SELECT * FROM cars WHERE id = ?", (member_ctx["car_id"],)).fetchone()
        if not car_row:
            raise HTTPException(status_code=404, detail="车队不存在")
        from_id = me_id if body.action in ("transfer", "to_public") else None
        to_id = body.to_member_id if body.action == "transfer" else (me_id if body.action == "claim_public" else None)
        try:
            res = create_transfer(
                conn,
                dict(car_row),
                action=body.action,
                from_member_id=from_id,
                to_member_id=to_id,
                amount_pct=body.amount_pct,
                note=body.note,
                created_by="member",
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "ok": True,
        "transfer_id": res["transfer_id"],
        "quota_pool": {
            "period": res["period"],
            "public_available_pct": res["public_available_pct"],
            "public_total_in_pct": res["public_total_in_pct"],
            "public_total_claimed_pct": res["public_total_claimed_pct"],
        },
    }

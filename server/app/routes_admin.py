from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from .auth import (
    ADMIN_COOKIE_NAME,
    encode_invite_code,
    generate_member_token,
    make_admin_cookie,
    require_admin,
    verify_admin_key,
)
from .config import Settings
from .db import Database, utc_now_iso
from .models import (
    AdminTransferRequest,
    AnomalyActionRequest,
    CarCreateRequest,
    CarUpdateRequest,
    LoginRequest,
    MemberCreateRequest,
    MemberUpdateRequest,
    safe_json_loads,
)
from .reconcile import compute_car_summary, reconcile_car
from .transfers import compute_car_quota_pool, create_transfer, delete_transfer

router = APIRouter(tags=["admin"])


def _resolve_public_url(request: Request) -> str:
    settings: Settings = request.app.state.settings
    if settings.public_url:
        return settings.public_url
    return str(request.base_url).rstrip("/")


@router.post("/api/admin/login")
def admin_login(body: LoginRequest, request: Request, response: Response):
    settings: Settings = request.app.state.settings
    if not verify_admin_key(body.admin_key, settings):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="管理员密钥错误")
    cookie_val = make_admin_cookie(settings)
    response.set_cookie(
        key=ADMIN_COOKIE_NAME,
        value=cookie_val,
        max_age=settings.session_ttl_seconds,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="strict",
        path="/",
    )
    return {"ok": True}


@router.post("/api/admin/logout")
def admin_logout(response: Response):
    response.delete_cookie(key=ADMIN_COOKIE_NAME, path="/")
    return {"ok": True}


@router.get("/api/admin/auth/check")
def admin_auth_check(_: None = Depends(require_admin)):
    return {"authenticated": True}


@router.get("/api/admin/overview")
def admin_fleet_overview(
    request: Request,
    days: int = Query(default=7, ge=1, le=90),
    include_archived: bool = False,
    _: None = Depends(require_admin),
):
    db: Database = request.app.state.db
    with db.session() as conn:
        if include_archived:
            cars = [dict(r) for r in conn.execute("SELECT * FROM cars ORDER BY status ASC, id ASC").fetchall()]
        else:
            cars = [
                dict(r)
                for r in conn.execute("SELECT * FROM cars WHERE status = 'active' ORDER BY id ASC").fetchall()
            ]
        fleet = [compute_car_summary(conn, c, days=days) for c in cars]
    return {
        "server_time": utc_now_iso(),
        "public_url": _resolve_public_url(request),
        "days": days,
        "cars": fleet,
    }


@router.get("/api/summary")
def api_summary_compat(
    request: Request,
    car_id: int | None = None,
    days: int = Query(default=7, ge=1, le=90),
    _: None = Depends(require_admin),
):
    """Spec §7.3 compatible summary endpoint (supports single car_id or full fleet)."""
    db: Database = request.app.state.db
    with db.session() as conn:
        if car_id is not None:
            row = conn.execute("SELECT * FROM cars WHERE id = ?", (car_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="车队不存在")
            return compute_car_summary(conn, dict(row), days=days)
        cars = [dict(r) for r in conn.execute("SELECT * FROM cars WHERE status = 'active' ORDER BY id ASC").fetchall()]
        return {
            "server_time": utc_now_iso(),
            "days": days,
            "cars": [compute_car_summary(conn, c, days=days) for c in cars],
        }


@router.get("/api/admin/cars")
def list_cars(request: Request, _: None = Depends(require_admin)):
    db: Database = request.app.state.db
    with db.session() as conn:
        rows = conn.execute("SELECT * FROM cars ORDER BY status ASC, id ASC").fetchall()
    return [
        {**dict(r), "pool_mode_overrides": safe_json_loads(r["pool_mode_overrides_json"], {})}
        for r in rows
    ]


@router.post("/api/admin/cars", status_code=201)
def create_car(body: CarCreateRequest, request: Request, _: None = Depends(require_admin)):
    db: Database = request.app.state.db
    now = utc_now_iso()
    with db.session() as conn:
        cur = conn.execute(
            """
            INSERT INTO cars (
                name, tier, car_type, max_seats, heartbeat_interval_sec,
                offline_multiplier, alert_tolerance, share_mode,
                pool_mode_overrides_json, notes, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
            """,
            (
                body.name.strip(),
                body.tier,
                body.car_type,
                body.max_seats,
                body.heartbeat_interval_sec,
                body.offline_multiplier,
                body.alert_tolerance,
                body.share_mode,
                json.dumps(body.pool_mode_overrides, ensure_ascii=False),
                body.notes.strip(),
                now,
                now,
            ),
        )
        car_id = cur.lastrowid
        row = dict(conn.execute("SELECT * FROM cars WHERE id = ?", (car_id,)).fetchone())
    row["pool_mode_overrides"] = safe_json_loads(row.get("pool_mode_overrides_json"), {})
    return row


@router.patch("/api/admin/cars/{car_id}")
def update_car(car_id: int, body: CarUpdateRequest, request: Request, _: None = Depends(require_admin)):
    db: Database = request.app.state.db
    with db.session() as conn:
        existing = conn.execute("SELECT * FROM cars WHERE id = ?", (car_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="车队不存在")

        updates: dict[str, Any] = {"updated_at": utc_now_iso()}
        data = body.model_dump(exclude_none=True)
        if "pool_mode_overrides" in data:
            updates["pool_mode_overrides_json"] = json.dumps(data.pop("pool_mode_overrides"), ensure_ascii=False)
        for k, v in data.items():
            updates[k] = v.strip() if isinstance(v, str) else v

        set_clause = ", ".join(f"{k} = ?" for k in updates.keys())
        conn.execute(f"UPDATE cars SET {set_clause} WHERE id = ?", (*updates.values(), car_id))
        row = dict(conn.execute("SELECT * FROM cars WHERE id = ?", (car_id,)).fetchone())
    row["pool_mode_overrides"] = safe_json_loads(row.get("pool_mode_overrides_json"), {})
    return row


@router.delete("/api/admin/cars/{car_id}")
def delete_car(car_id: int, request: Request, _: None = Depends(require_admin)):
    db: Database = request.app.state.db
    with db.session() as conn:
        deleted = conn.execute("DELETE FROM cars WHERE id = ?", (car_id,)).rowcount
        if not deleted:
            raise HTTPException(status_code=404, detail="车队不存在")
    return {"ok": True}


@router.get("/api/admin/members")
def list_members(request: Request, car_id: int | None = None, _: None = Depends(require_admin)):
    db: Database = request.app.state.db
    public_url = _resolve_public_url(request)
    with db.session() as conn:
        if car_id is not None:
            rows = conn.execute(
                """
                SELECT m.*, c.name AS car_name, c.heartbeat_interval_sec
                FROM members m JOIN cars c ON c.id = m.car_id
                WHERE m.car_id = ?
                ORDER BY m.role DESC, m.id ASC
                """,
                (car_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT m.*, c.name AS car_name, c.heartbeat_interval_sec
                FROM members m JOIN cars c ON c.id = m.car_id
                ORDER BY m.car_id ASC, m.role DESC, m.id ASC
                """
            ).fetchall()
    result = []
    for r in rows:
        d = dict(r)
        d["active"] = bool(d["active"])
        d["invite_code"] = encode_invite_code(
            public_url,
            d["token"],
            d["name"],
            d["car_name"],
            int(d["heartbeat_interval_sec"]),
        )
        result.append(d)
    return result


@router.post("/api/admin/members", status_code=201)
def create_member(body: MemberCreateRequest, request: Request, _: None = Depends(require_admin)):
    db: Database = request.app.state.db
    public_url = _resolve_public_url(request)
    now = utc_now_iso()
    token = generate_member_token()
    with db.session() as conn:
        car = conn.execute("SELECT * FROM cars WHERE id = ?", (body.car_id,)).fetchone()
        if not car:
            raise HTTPException(status_code=404, detail="目标车队不存在")
        cur = conn.execute(
            """
            INSERT INTO members (car_id, name, role, token, share_weight, active, created_at)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (body.car_id, body.name.strip(), body.role, token, body.share_weight, now),
        )
        member_id = cur.lastrowid
        row = dict(conn.execute("SELECT * FROM members WHERE id = ?", (member_id,)).fetchone())
    row["active"] = bool(row["active"])
    row["car_name"] = car["name"]
    row["invite_code"] = encode_invite_code(
        public_url,
        row["token"],
        row["name"],
        car["name"],
        int(car["heartbeat_interval_sec"]),
    )
    return row


@router.patch("/api/admin/members/{member_id}")
def update_member(member_id: int, body: MemberUpdateRequest, request: Request, _: None = Depends(require_admin)):
    db: Database = request.app.state.db
    public_url = _resolve_public_url(request)
    with db.session() as conn:
        existing = conn.execute("SELECT * FROM members WHERE id = ?", (member_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="成员不存在")

        data = body.model_dump(exclude_none=True)
        if "car_id" in data:
            target_car = conn.execute("SELECT id FROM cars WHERE id = ?", (data["car_id"],)).fetchone()
            if not target_car:
                raise HTTPException(status_code=404, detail="目标车队不存在")
        if "active" in data:
            data["active"] = 1 if data["active"] else 0
        if "name" in data:
            data["name"] = data["name"].strip()

        if data:
            set_clause = ", ".join(f"{k} = ?" for k in data.keys())
            conn.execute(f"UPDATE members SET {set_clause} WHERE id = ?", (*data.values(), member_id))

        row = dict(
            conn.execute(
                """
                SELECT m.*, c.name AS car_name, c.heartbeat_interval_sec
                FROM members m JOIN cars c ON c.id = m.car_id
                WHERE m.id = ?
                """,
                (member_id,),
            ).fetchone()
        )
    row["active"] = bool(row["active"])
    row["invite_code"] = encode_invite_code(
        public_url,
        row["token"],
        row["name"],
        row["car_name"],
        int(row["heartbeat_interval_sec"]),
    )
    return row


@router.post("/api/admin/members/{member_id}/rotate-token")
def rotate_member_token(member_id: int, request: Request, _: None = Depends(require_admin)):
    db: Database = request.app.state.db
    public_url = _resolve_public_url(request)
    new_token = generate_member_token()
    with db.session() as conn:
        updated = conn.execute("UPDATE members SET token = ? WHERE id = ?", (new_token, member_id)).rowcount
        if not updated:
            raise HTTPException(status_code=404, detail="成员不存在")
        row = dict(
            conn.execute(
                """
                SELECT m.*, c.name AS car_name, c.heartbeat_interval_sec
                FROM members m JOIN cars c ON c.id = m.car_id
                WHERE m.id = ?
                """,
                (member_id,),
            ).fetchone()
        )
    row["active"] = bool(row["active"])
    row["invite_code"] = encode_invite_code(
        public_url,
        row["token"],
        row["name"],
        row["car_name"],
        int(row["heartbeat_interval_sec"]),
    )
    return row


@router.delete("/api/admin/members/{member_id}")
def delete_member(member_id: int, request: Request, _: None = Depends(require_admin)):
    db: Database = request.app.state.db
    with db.session() as conn:
        deleted = conn.execute("DELETE FROM members WHERE id = ?", (member_id,)).rowcount
        if not deleted:
            raise HTTPException(status_code=404, detail="成员不存在")
    return {"ok": True}


@router.get("/api/admin/cars/{car_id}/reconcile")
def get_car_reconcile(
    car_id: int,
    request: Request,
    hours: int = Query(default=24, ge=1, le=168),
    persist: bool = False,
    _: None = Depends(require_admin),
):
    db: Database = request.app.state.db
    with db.session() as conn:
        car = conn.execute("SELECT * FROM cars WHERE id = ?", (car_id,)).fetchone()
        if not car:
            raise HTTPException(status_code=404, detail="车队不存在")
        return reconcile_car(conn, dict(car), hours=hours, persist=persist)


@router.get("/api/admin/anomalies")
def list_anomalies(
    request: Request,
    car_id: int | None = None,
    status_filter: str = Query(default="open", alias="status"),
    _: None = Depends(require_admin),
):
    db: Database = request.app.state.db
    with db.session() as conn:
        clauses = []
        params: list[Any] = []
        if car_id is not None:
            clauses.append("a.car_id = ?")
            params.append(car_id)
        if status_filter != "all":
            clauses.append("a.status = ?")
            params.append(status_filter)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = conn.execute(
            f"""
            SELECT a.*, c.name AS car_name, m.name AS member_name
            FROM anomalies a
            JOIN cars c ON c.id = a.car_id
            LEFT JOIN members m ON m.id = a.member_id
            {where}
            ORDER BY a.ts DESC
            LIMIT 100
            """,
            tuple(params),
        ).fetchall()
    return [{**dict(r), "details": safe_json_loads(r["details_json"], {})} for r in rows]


@router.patch("/api/admin/anomalies/{anomaly_id}")
def update_anomaly_status(
    anomaly_id: int,
    body: AnomalyActionRequest,
    request: Request,
    _: None = Depends(require_admin),
):
    db: Database = request.app.state.db
    with db.session() as conn:
        updated = conn.execute(
            "UPDATE anomalies SET status = ? WHERE id = ?",
            (body.status, anomaly_id),
        ).rowcount
        if not updated:
            raise HTTPException(status_code=404, detail="异常记录不存在")
    return {"ok": True, "id": anomaly_id, "status": body.status}


@router.get("/api/admin/cars/{car_id}/transfers")
def admin_list_car_transfers(
    car_id: int,
    request: Request,
    period: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    _: None = Depends(require_admin),
):
    db: Database = request.app.state.db
    with db.session() as conn:
        car = conn.execute("SELECT * FROM cars WHERE id = ?", (car_id,)).fetchone()
        if not car:
            raise HTTPException(status_code=404, detail="车队不存在")
        members = [dict(r) for r in conn.execute("SELECT * FROM members WHERE car_id = ? ORDER BY id ASC", (car_id,)).fetchall()]
        return compute_car_quota_pool(conn, dict(car), members, period=period)


@router.post("/api/admin/cars/{car_id}/transfers")
def admin_create_car_transfer(
    car_id: int,
    body: AdminTransferRequest,
    request: Request,
    _: None = Depends(require_admin),
):
    db: Database = request.app.state.db
    with db.session() as conn:
        car = conn.execute("SELECT * FROM cars WHERE id = ?", (car_id,)).fetchone()
        if not car:
            raise HTTPException(status_code=404, detail="车队不存在")
        try:
            res = create_transfer(
                conn,
                dict(car),
                action=body.action,
                from_member_id=body.from_member_id,
                to_member_id=body.to_member_id,
                amount_pct=body.amount_pct,
                note=body.note,
                created_by="admin",
                period=body.period,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, **res}


@router.delete("/api/admin/cars/{car_id}/transfers/{transfer_id}")
def admin_delete_car_transfer(
    car_id: int,
    transfer_id: int,
    request: Request,
    _: None = Depends(require_admin),
):
    db: Database = request.app.state.db
    with db.session() as conn:
        car = conn.execute("SELECT * FROM cars WHERE id = ?", (car_id,)).fetchone()
        if not car:
            raise HTTPException(status_code=404, detail="车队不存在")
        try:
            res = delete_transfer(conn, dict(car), transfer_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, **res}

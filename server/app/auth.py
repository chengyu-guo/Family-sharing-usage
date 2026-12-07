from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

from fastapi import HTTPException, Request, status

from .config import Settings
from .db import Database

ADMIN_COOKIE_NAME = "agy_admin_session"


def generate_member_token() -> str:
    return "m_" + secrets.token_urlsafe(24)


def make_admin_cookie(settings: Settings) -> str:
    exp = int(time.time()) + settings.session_ttl_seconds
    sig = hmac.new(
        settings.admin_key.encode("utf-8"),
        f"admin:{exp}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{exp}.{sig}"


def verify_admin_cookie(cookie_val: str | None, settings: Settings) -> bool:
    if not cookie_val or "." not in cookie_val:
        return False
    exp_str, sig = cookie_val.split(".", 1)
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    expected = hmac.new(
        settings.admin_key.encode("utf-8"),
        f"admin:{exp}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(sig, expected)


def verify_admin_key(candidate: str | None, settings: Settings) -> bool:
    if not candidate:
        return False
    return hmac.compare_digest(candidate.strip(), settings.admin_key)


def extract_bearer(request: Request) -> str | None:
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None


def require_admin(request: Request) -> None:
    settings: Settings = request.app.state.settings
    bearer = extract_bearer(request)
    if bearer and verify_admin_key(bearer, settings):
        return
    cookie_val = request.cookies.get(ADMIN_COOKIE_NAME)
    if verify_admin_cookie(cookie_val, settings):
        return
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="需要管理员鉴权",
    )


def require_member(request: Request) -> dict[str, Any]:
    token = extract_bearer(request)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="缺少成员 Token",
        )
    db: Database = request.app.state.db
    with db.session() as conn:
        row = conn.execute(
            """
            SELECT m.*, c.name AS car_name, c.tier AS car_tier, c.car_type AS car_type,
                   c.heartbeat_interval_sec AS car_heartbeat_interval_sec,
                   c.offline_multiplier AS car_offline_multiplier,
                   c.alert_tolerance AS car_alert_tolerance,
                   c.share_mode AS car_share_mode,
                   c.pool_mode_overrides_json AS car_pool_mode_overrides_json,
                   c.status AS car_status
            FROM members m
            JOIN cars c ON c.id = m.car_id
            WHERE m.token = ? AND m.active = 1 AND c.status = 'active'
            """,
            (token,),
        ).fetchone()
    if not row:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="无效或已停用的成员 Token",
        )
    return dict(row)


def encode_invite_code(
    server_url: str,
    token: str,
    member_name: str,
    car_name: str,
    heartbeat_interval_sec: int = 300,
) -> str:
    payload = {
        "v": 1,
        "u": server_url.rstrip("/"),
        "t": token,
        "n": member_name,
        "c": car_name,
        "i": heartbeat_interval_sec,
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"AGY-{b64}"

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Settings:
    admin_key: str
    db_path: Path
    public_url: str
    retention_days: int
    cookie_secure: bool
    session_ttl_seconds: int = 86400 * 7


def load_settings() -> Settings:
    admin_key = os.getenv("ADMIN_KEY", "dev-admin-key-change-me").strip()
    if not admin_key:
        admin_key = "dev-admin-key-change-me"
    db_path = Path(os.getenv("DB_PATH", "./data/monitor.db"))
    public_url = os.getenv("PUBLIC_URL", "").strip().rstrip("/")
    retention_days = max(7, int(os.getenv("RETENTION_DAYS", "60")))
    cookie_secure = os.getenv("COOKIE_SECURE", "false").lower() in ("1", "true", "yes")
    return Settings(
        admin_key=admin_key,
        db_path=db_path,
        public_url=public_url,
        retention_days=retention_days,
        cookie_secure=cookie_secure,
    )

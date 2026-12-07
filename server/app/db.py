from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cars (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    tier TEXT NOT NULL DEFAULT '5x',
    car_type TEXT NOT NULL DEFAULT 'shared',
    max_seats INTEGER NOT NULL DEFAULT 6,
    heartbeat_interval_sec INTEGER NOT NULL DEFAULT 300,
    offline_multiplier REAL NOT NULL DEFAULT 2.5,
    alert_tolerance REAL NOT NULL DEFAULT 0.05,
    share_mode TEXT NOT NULL DEFAULT 'equal',
    pool_mode_overrides_json TEXT NOT NULL DEFAULT '{}',
    notes TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    car_id INTEGER NOT NULL REFERENCES cars(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'member',
    token TEXT NOT NULL UNIQUE,
    share_weight REAL NOT NULL DEFAULT 1.0,
    active INTEGER NOT NULL DEFAULT 1,
    last_seen TEXT,
    last_machine TEXT,
    last_account_email TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_members_car ON members(car_id);
CREATE INDEX IF NOT EXISTS idx_members_token ON members(token);

CREATE TABLE IF NOT EXISTS member_machines (
    member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    machine_id TEXT NOT NULL,
    hostname TEXT NOT NULL DEFAULT '',
    last_seen TEXT NOT NULL,
    last_session_count INTEGER NOT NULL DEFAULT 0,
    last_total_tokens INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (member_id, machine_id)
);

CREATE TABLE IF NOT EXISTS sessions (
    member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    source TEXT NOT NULL DEFAULT 'cli',
    session_id TEXT NOT NULL,
    machine_id TEXT NOT NULL DEFAULT '',
    models_json TEXT NOT NULL DEFAULT '{}',
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    thought_tokens INTEGER NOT NULL DEFAULT 0,
    step_count INTEGER NOT NULL DEFAULT 0,
    first_ts TEXT,
    last_ts TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (member_id, source, session_id)
);
CREATE INDEX IF NOT EXISTS idx_sessions_member ON sessions(member_id);

CREATE TABLE IF NOT EXISTS session_daily_usage (
    member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    source TEXT NOT NULL DEFAULT 'cli',
    session_id TEXT NOT NULL,
    date TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    thought_tokens INTEGER NOT NULL DEFAULT 0,
    steps INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (member_id, source, session_id, date, model)
);
CREATE INDEX IF NOT EXISTS idx_sdu_member_date ON session_daily_usage(member_id, date);

CREATE TABLE IF NOT EXISTS usage_buckets (
    member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    source TEXT NOT NULL DEFAULT 'cli',
    session_id TEXT NOT NULL,
    bucket_ts TEXT NOT NULL,
    pool_group TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    thought_tokens INTEGER NOT NULL DEFAULT 0,
    steps INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (member_id, source, session_id, bucket_ts, pool_group)
);
CREATE INDEX IF NOT EXISTS idx_buckets_member_ts ON usage_buckets(member_id, pool_group, bucket_ts);

-- Same 5-min buckets split by model family (newer clients). usage_buckets keeps the pool totals; usage an
-- old client reported without a model is the difference between the two.
CREATE TABLE IF NOT EXISTS model_buckets (
    member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    source TEXT NOT NULL DEFAULT 'cli',
    session_id TEXT NOT NULL,
    bucket_ts TEXT NOT NULL,
    model TEXT NOT NULL,
    pool_group TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    thought_tokens INTEGER NOT NULL DEFAULT 0,
    steps INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (member_id, source, session_id, bucket_ts, model)
);
CREATE INDEX IF NOT EXISTS idx_mbuckets_member_ts ON model_buckets(member_id, pool_group, bucket_ts);

CREATE TABLE IF NOT EXISTS quota_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    car_id INTEGER NOT NULL REFERENCES cars(id) ON DELETE CASCADE,
    member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    account_email TEXT NOT NULL DEFAULT '',
    ts TEXT NOT NULL,
    group_name TEXT NOT NULL,
    canonical_group TEXT NOT NULL,
    window_name TEXT NOT NULL,
    remaining_fraction REAL NOT NULL,
    reset_time TEXT NOT NULL DEFAULT '',
    disabled INTEGER NOT NULL DEFAULT 0,
    prompt_credits REAL,
    flow_credits REAL,
    raw_json TEXT NOT NULL DEFAULT '{}',
    report_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_qs_car_group_ts ON quota_snapshots(car_id, canonical_group, window_name, ts);
CREATE INDEX IF NOT EXISTS idx_qs_ts ON quota_snapshots(ts);
CREATE UNIQUE INDEX IF NOT EXISTS idx_qs_report_dedupe ON quota_snapshots(member_id, report_id, group_name, window_name) WHERE report_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS heartbeats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    car_id INTEGER NOT NULL REFERENCES cars(id) ON DELETE CASCADE,
    member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    machine_id TEXT NOT NULL DEFAULT '',
    ts TEXT NOT NULL,
    hostname TEXT NOT NULL DEFAULT '',
    local_session_count INTEGER NOT NULL DEFAULT 0,
    local_total_tokens INTEGER NOT NULL DEFAULT 0,
    has_quota INTEGER NOT NULL DEFAULT 0,
    report_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_hb_car_ts ON heartbeats(car_id, ts);
CREATE INDEX IF NOT EXISTS idx_hb_member_ts ON heartbeats(member_id, ts);
CREATE UNIQUE INDEX IF NOT EXISTS idx_hb_report_dedupe ON heartbeats(member_id, report_id) WHERE report_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS anomalies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    car_id INTEGER NOT NULL REFERENCES cars(id) ON DELETE CASCADE,
    member_id INTEGER REFERENCES members(id) ON DELETE SET NULL,
    dedupe_key TEXT UNIQUE,
    kind TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'medium',
    ts TEXT NOT NULL,
    window_start TEXT,
    window_end TEXT,
    group_name TEXT NOT NULL DEFAULT '',
    drop_fraction REAL,
    summary TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_anomalies_car_status ON anomalies(car_id, status, ts);

CREATE TABLE IF NOT EXISTS quota_transfers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    car_id INTEGER NOT NULL REFERENCES cars(id) ON DELETE CASCADE,
    period TEXT NOT NULL,
    kind TEXT NOT NULL, -- 'transfer' | 'to_public' | 'claim_public'
    from_member_id INTEGER REFERENCES members(id) ON DELETE SET NULL,
    to_member_id INTEGER REFERENCES members(id) ON DELETE SET NULL,
    amount_pct REAL NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT 'member',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_qt_car_period ON quota_transfers(car_id, period, id);
"""


# Columns added after the first release; ALTER only when missing so old databases keep working.
_MIGRATIONS: list[tuple[str, str, str]] = [
    ("members", "quota_capable_at", "TEXT"),
    ("members", "quota_error", "TEXT NOT NULL DEFAULT ''"),
    ("cars", "last_quota_received_at", "TEXT"),
]


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, decl in _MIGRATIONS:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    @contextmanager
    def session(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.session() as conn:
            conn.executescript(SCHEMA_SQL)
            _migrate(conn)

    def prune_old_records(self, retention_days: int) -> dict[str, int]:
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=retention_days)
        ).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        with self.session() as conn:
            hb_deleted = conn.execute("DELETE FROM heartbeats WHERE ts < ?", (cutoff,)).rowcount
            qs_deleted = conn.execute("DELETE FROM quota_snapshots WHERE ts < ?", (cutoff,)).rowcount
        return {"heartbeats_deleted": hb_deleted, "quota_snapshots_deleted": qs_deleted}

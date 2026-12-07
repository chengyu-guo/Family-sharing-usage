from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "server") not in sys.path:
    sys.path.insert(0, str(ROOT / "server"))
if str(ROOT / "client-py") not in sys.path:
    sys.path.insert(0, str(ROOT / "client-py"))


def _encode_varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _encode_field_varint(field_num: int, val: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(val)


def _encode_field_bytes(field_num: int, raw: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(raw)) + raw


def build_usage_metadata_proto(
    *,
    model_enum: int,
    prompt: int,
    output: int,
    cached: int = 0,
    thought: int = 0,
    ts_unix: int | None = None,
) -> bytes:
    usage = bytearray()
    usage += _encode_field_varint(1, model_enum)
    usage += _encode_field_varint(2, prompt)
    usage += _encode_field_varint(3, output)
    if cached:
        usage += _encode_field_varint(5, cached)
    if thought:
        usage += _encode_field_varint(9, thought)

    meta = bytearray()
    meta += _encode_field_bytes(9, bytes(usage))
    if ts_unix is not None:
        ts_msg = _encode_field_varint(1, ts_unix) + _encode_field_varint(2, 0)
        meta += _encode_field_bytes(6, ts_msg)
    return bytes(meta)


def build_gen_metadata_proto(model_name: str, model_enum: int) -> bytes:
    # Mirrors real agy 1.5.15 layout: field 3 = enum varint, field 21 = display name,
    # field 20 "model_enum" kv carries only a placeholder string (must be ignored).
    kv = _encode_field_bytes(1, b"model_enum") + _encode_field_bytes(2, f"MODEL_PLACEHOLDER_M{model_enum % 1000}".encode("utf-8"))
    inner = _encode_field_varint(3, model_enum) + _encode_field_bytes(20, kv) + _encode_field_bytes(21, model_name.encode("utf-8"))
    return _encode_field_bytes(1, inner)


def create_fake_conversation_db(
    db_path: Path,
    steps_spec: list[dict],
    gen_meta_spec: list[tuple[str, int]] | None = None,
    wal_mode: bool = True,
) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    if wal_mode:
        conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type TEXT, step_payload BLOB, metadata BLOB)")
    conn.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB, size INTEGER)")

    for i, st in enumerate(steps_spec):
        meta = st.get("raw_metadata")
        if meta is None:
            meta = build_usage_metadata_proto(
                model_enum=st["model_enum"],
                prompt=st["prompt"],
                output=st["output"],
                cached=st.get("cached", 0),
                thought=st.get("thought", 0),
                ts_unix=st.get("ts_unix"),
            )
        payload = st.get("step_payload", b"TOP_SECRET_USER_PROMPT_DO_NOT_LEAK_/Users/alice/secret.py")
        conn.execute(
            "INSERT INTO steps (idx, step_type, step_payload, metadata) VALUES (?, ?, ?, ?)",
            (i, "model", payload, meta),
        )

    for i, (mname, menum) in enumerate(gen_meta_spec or []):
        blob = build_gen_metadata_proto(mname, menum)
        conn.execute("INSERT INTO gen_metadata (idx, data, size) VALUES (?, ?, ?)", (i, blob, len(blob)))

    conn.commit()
    conn.close()
    return db_path


@pytest.fixture
def server_client(tmp_path: Path):
    from fastapi.testclient import TestClient
    from app.config import Settings
    from app.main import create_app

    settings = Settings(
        admin_key="test-super-secret-admin-key",
        db_path=tmp_path / "monitor.db",
        public_url="https://usage.example.com",
        retention_days=60,
        cookie_secure=False,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        yield client

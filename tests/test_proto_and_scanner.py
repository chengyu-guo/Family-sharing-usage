from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import agy_reporter as rep
from conftest import create_fake_conversation_db


def test_scanner_parses_proto_gen_metadata_and_privacy(tmp_path: Path):
    conv_dir = tmp_path / "conversations"
    ts1 = 1795700100  # 2026-11-27T...
    ts2 = 1795700400

    db_path = create_fake_conversation_db(
        conv_dir / "sess-alpha.db",
        steps_spec=[
            {
                "model_enum": 1532,  # built-in -> Gemini 4 Neon (High)
                "prompt": 10000,
                "output": 1500,
                "cached": 6000,
                "thought": 800,
                "ts_unix": ts1,
                "step_payload": b"PRIVATE_CODE_SECRET_PASSWORD_12345_C:\\Users\\bob\\bank.py",
            },
            {
                "model_enum": 1999,  # mapped dynamically via gen_metadata
                "prompt": 4000,
                "output": 500,
                "cached": 0,
                "thought": 0,
                "ts_unix": None,  # missing timestamp -> filled from adjacent step!
            },
            {
                "raw_metadata": b"\xff\xff\xff\x12\x7f\x01",  # corrupt protobuf row -> skipped gracefully!
            },
        ],
        gen_meta_spec=[("custom-future-model-x", 1999)],
        wal_mode=True,
    )

    sessions, fps = rep.scan_conversations([("cli", conv_dir)])
    assert len(sessions) == 1
    s = sessions[0]
    assert s["session_id"] == "sess-alpha"
    assert s["source"] == "cli"
    assert s["prompt_tokens"] == 14000
    assert s["output_tokens"] == 2000
    assert s["cached_tokens"] == 6000
    assert s["thought_tokens"] == 800
    assert s["step_count"] == 2
    assert "Gemini 4 Neon (High)" in s["models"]
    assert "custom-future-model-x" in s["models"]
    assert len(s["daily"]) == 2
    assert len(s["time_buckets"]) >= 1

    # Acceptance #8: Hard privacy check — zero prompt content or file paths leak!
    dumped = json.dumps(s, ensure_ascii=False)
    assert "PRIVATE_CODE_SECRET" not in dumped
    assert "bank.py" not in dumped
    assert "TOP_SECRET_USER_PROMPT" not in dumped

    # WAL fingerprint must detect active writes sitting only in -wal
    fp_before = fps["cli:sess-alpha"]
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA wal_autocheckpoint=0;")
    conn.execute(
        "INSERT INTO steps (idx, step_type, step_payload, metadata) VALUES (?, ?, ?, ?)",
        (99, "model", b"ignore", b""),
    )
    conn.commit()
    fp_after = rep.compute_file_fingerprint(db_path)
    conn.close()
    assert fp_after != fp_before


def test_offline_queue_persists_and_drains_when_server_recovers(tmp_path: Path, monkeypatch):
    conv_dir = tmp_path / "conversations"
    create_fake_conversation_db(
        conv_dir / "sess-offline.db",
        steps_spec=[
            {"model_enum": 402, "prompt": 5000, "output": 800, "cached": 1000, "thought": 200, "ts_unix": 1795700100}
        ],
    )

    state = rep.OfflineState(data_dir=tmp_path / "helper_state")
    cfg = {
        "server_url": "http://127.0.0.1:9999",
        "member_token": "m_test",
        "member_name": "Alice",
        "machine_id": "mch_alice_1",
    }

    class FakeSampler:
        capable = True
        last_error = ""
        last_attempt = 0.0
        calls = 0

        def sample(self):
            import time as _t

            FakeSampler.calls += 1
            self.last_attempt = _t.time()
            return {
                "source": "agy_cli_usage",
                "sampled_at": "2026-11-27T13:00:00Z",
                "groups": [
                    {
                        "name": "Claude/GPT",
                        "buckets": [{"window": "5h", "remaining_fraction": 0.85, "reset_time": "2026-11-27T18:00:00Z"}],
                    }
                ],
            }

    sampler = FakeSampler()

    # 1. Server is DOWN -> sync_once fails gracefully and persists the heartbeat to offline_queue.json
    def fail_post(url, token, body):
        raise ConnectionRefusedError("server offline")

    monkeypatch.setattr(rep, "_post_json", fail_post)
    ok1 = rep.sync_once(cfg, state, sampler, sources=[("cli", conv_dir)])
    ok2 = rep.sync_once(cfg, state, sampler, sources=[("cli", conv_dir)])
    assert ok1 is False and ok2 is False
    assert len(state.queue) == 2

    # Reload from disk to verify persistence across restarts
    state_reloaded = rep.OfflineState(data_dir=tmp_path / "helper_state")
    assert len(state_reloaded.queue) == 2
    assert state_reloaded.queue[0]["replayed"] is True
    assert state_reloaded.queue[0]["quota"] is None  # quota is never queued: stale samples are useless
    assert state_reloaded.queue[0]["quota_capable"] is True
    assert FakeSampler.calls == 0

    # 2. Server comes BACK UP -> drains /report/batch first, then uploads dirty sessions to /report
    calls: list[tuple[str, dict]] = []

    def ok_post(url, token, body):
        calls.append((url, body))
        return 200, '{"ok": true}'

    monkeypatch.setattr(rep, "_post_json", ok_post)
    ok3 = rep.sync_once(cfg, state_reloaded, sampler, sources=[("cli", conv_dir)])
    assert ok3 is True
    assert len(state_reloaded.queue) == 0
    assert calls[0][0].endswith("/report/batch")
    assert len(calls[0][1]["items"]) == 2
    assert calls[1][0].endswith("/report")
    assert len(calls[1][1]["sessions"]) == 1
    assert calls[1][1]["sessions"][0]["session_id"] == "sess-offline"

    # 3. Next sync with unchanged session sends empty sessions (heartbeat only)
    calls.clear()
    ok4 = rep.sync_once(cfg, state_reloaded, sampler, sources=[("cli", conv_dir)])
    assert ok4 is True
    assert len(calls) == 1
    assert calls[0][0].endswith("/report")
    assert calls[0][1]["sessions"] == []
    assert FakeSampler.calls == 0  # server did not ask

    # 4. Server designates this machine and asks for a sample -> one extra /report carrying quota
    calls.clear()

    def ask_post(url, token, body):
        calls.append((url, body))
        return 200, '{"ok": true, "sample_quota": true, "quota_min_interval_sec": 300}'

    monkeypatch.setattr(rep, "_post_json", ask_post)
    assert rep.sync_once(cfg, state_reloaded, sampler, sources=[("cli", conv_dir)]) is True
    assert FakeSampler.calls == 1
    assert len(calls) == 2
    assert calls[1][1]["quota"]["groups"][0]["buckets"][0]["remaining_fraction"] == 0.85
    assert calls[1][1]["sessions"] == []

    # 5. Asked again right away -> the 300s floor blocks a second /usage call
    calls.clear()
    assert rep.sync_once(cfg, state_reloaded, sampler, sources=[("cli", conv_dir)]) is True
    assert FakeSampler.calls == 1
    assert len(calls) == 1


def test_orchestrator_pool_follows_commander_model():
    import agy_reporter as r
    from server.app.reconcile import classify_model_pool
    cases = {
        "Orchestrator (Neon)": "gemini",
        "Orchestrator (Carbon)": "gemini",
        "Orchestrator (Argon)": "gemini",
        "Orchestrator (Claude Opus 5.5)": "claude_gpt",
        "Orchestrator": "other",  # commander unknown: do not guess a pool
        "Gemini 4 Hydrogen (XHigh)": "gemini",
        "Claude Sonnet 5.5": "claude_gpt",
    }
    for name, pool in cases.items():
        assert r.classify_pool_group(name) == pool, name
        assert classify_model_pool(name) == pool, name


def test_parse_usage_output_and_gate():
    sample = (
        '{"status":"SUCCESS","response":"x","num_turns":0,"command":{"name":"usage","data":{"groups":['
        '{"name":"Gemini Models","buckets":[{"id":"gemini-weekly","window":"weekly","remaining_fraction":0.5627,'
        '"reset_time":"2026-12-08T06:25:12Z"},{"id":"gemini-5h","window":"5h","remaining_fraction":1,'
        '"reset_time":"2026-12-05T21:37:23Z"}]},{"name":"Claude and GPT models","buckets":[{"window":"5h",'
        '"remaining_fraction":1.2,"reset_time":"1970-01-01T00:00:00Z"}]}]}}}\ntrailing garbage'
    )
    q = rep.parse_usage_output("noise before " + sample)
    assert q["source"] == "agy_cli_usage" and q["sampled_at"].endswith("Z")
    g = {x["name"]: x["buckets"] for x in q["groups"]}
    assert g["Gemini Models"][0] == {
        "window": "weekly", "remaining_fraction": 0.5627, "reset_time": "2026-12-08T06:25:12Z", "disabled": False
    }
    assert g["Claude and GPT models"][0]["remaining_fraction"] == 1.0  # clamped
    assert g["Claude and GPT models"][0]["reset_time"] == ""  # epoch placeholder dropped

    import pytest

    with pytest.raises(ValueError):
        rep.parse_usage_output('{"status":"ERROR","response":"Please sign in"}')
    with pytest.raises(ValueError):
        rep.parse_usage_output("Opening browser for login...")

    assert rep.parse_proxy_server("127.0.0.1:7890") == "http://127.0.0.1:7890"
    assert rep.parse_proxy_server("http=a:1;https=b:2") == "http://b:2"
    assert rep.parse_proxy_server("http://x:3") == "http://x:3"
    assert rep.parse_proxy_server("") is None

    gate = rep.should_sample_quota
    assert gate("auto", True, 1000.0, 0.0, 300) is True
    assert gate("auto", False, 1000.0, 0.0, 300) is False
    assert gate("always", False, 1000.0, 0.0, 300) is True
    assert gate("never", True, 1000.0, 0.0, 300) is False
    assert gate("auto", True, 1000.0, 800.0, 300) is False  # floor
    assert gate("always", True, 1000.0, 800.0, 60) is False  # server can't lower the 300s floor
    assert gate("auto", True, 1000.0, 500.0, 600) is False  # server can raise it

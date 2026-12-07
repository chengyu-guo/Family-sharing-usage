from __future__ import annotations

from datetime import datetime, timedelta, timezone

import agy_reporter as rep


ADMIN_HEADERS = {"Authorization": "Bearer test-super-secret-admin-key"}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def test_auth_and_cookie_login(server_client):
    # Unauthenticated admin requests rejected (Acceptance #7)
    assert server_client.get("/api/admin/overview").status_code == 401
    assert server_client.get("/api/summary").status_code == 401

    # Wrong admin key rejected
    assert server_client.post("/api/admin/login", json={"admin_key": "wrong"}).status_code == 401

    # Valid cookie login grants access without URL key
    r = server_client.post("/api/admin/login", json={"admin_key": "test-super-secret-admin-key"})
    assert r.status_code == 200
    assert server_client.get("/api/admin/auth/check").status_code == 200

    # Invalid member token rejected (Acceptance #7)
    bad = server_client.post("/report", headers={"Authorization": "Bearer m_invalid"}, json={"heartbeat": True})
    assert bad.status_code == 401


def test_multicar_isolation_idempotency_and_daily_non_clobber(server_client):
    # Create two separate cars
    car_a = server_client.post(
        "/api/admin/cars",
        headers=ADMIN_HEADERS,
        json={"name": "20x 共享1号车", "tier": "20x", "car_type": "shared", "heartbeat_interval_sec": 300},
    ).json()
    car_b = server_client.post(
        "/api/admin/cars",
        headers=ADMIN_HEADERS,
        json={"name": "5x 朋友车", "tier": "5x", "car_type": "friends", "heartbeat_interval_sec": 300},
    ).json()

    alice = server_client.post(
        "/api/admin/members",
        headers=ADMIN_HEADERS,
        json={"car_id": car_a["id"], "name": "Alice", "role": "member", "share_weight": 1.0},
    ).json()
    bob = server_client.post(
        "/api/admin/members",
        headers=ADMIN_HEADERS,
        json={"car_id": car_b["id"], "name": "Bob", "role": "member", "share_weight": 1.0},
    ).json()

    # Verify invite code decodes cleanly in client
    parsed_invite = rep.parse_invite_code(alice["invite_code"])
    assert parsed_invite["member_token"] == alice["token"]
    assert parsed_invite["car_name"] == "20x 共享1号车"

    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")

    # Alice uploads Session 1 on today
    p1 = {
        "report_id": "r1",
        "member_name": "Alice",
        "machine": "alice-pc",
        "machine_id": "m_a1",
        "reported_at": _iso(now),
        "heartbeat": True,
        "sessions": [
            {
                "session_id": "s1",
                "source": "cli",
                "models": {"claude-opus-5-5-high": {"prompt": 1000, "output": 200, "cached": 500, "thought": 100, "steps": 2}},
                "daily": [{"date": today, "model": "claude-opus-5-5-high", "prompt": 1000, "output": 200, "cached": 500, "thought": 100, "steps": 2}],
                "prompt_tokens": 1000,
                "output_tokens": 200,
                "cached_tokens": 500,
                "thought_tokens": 100,
                "step_count": 2,
            }
        ],
        "local_summary": {"session_count": 1, "total_tokens": 1800},
    }
    assert server_client.post("/report", headers={"Authorization": f"Bearer {alice['token']}"}, json=p1).status_code == 200

    # Alice uploads ONLY Session 2 (same day, same model!) -> MUST NOT overwrite Session 1!
    p2 = {
        "report_id": "r2",
        "member_name": "Alice",
        "machine": "alice-pc",
        "machine_id": "m_a1",
        "reported_at": _iso(now + timedelta(minutes=5)),
        "heartbeat": True,
        "sessions": [
            {
                "session_id": "s2",
                "source": "cli",
                "models": {"claude-opus-5-5-high": {"prompt": 2000, "output": 300, "cached": 1000, "thought": 200, "steps": 3}},
                "daily": [{"date": today, "model": "claude-opus-5-5-high", "prompt": 2000, "output": 300, "cached": 1000, "thought": 200, "steps": 3}],
                "prompt_tokens": 2000,
                "output_tokens": 300,
                "cached_tokens": 1000,
                "thought_tokens": 200,
                "step_count": 3,
            }
        ],
        "local_summary": {"session_count": 2, "total_tokens": 5300},
    }
    assert server_client.post("/report", headers={"Authorization": f"Bearer {alice['token']}"}, json=p2).status_code == 200

    # Repeat p2 (Acceptance #3: Idempotency!)
    assert server_client.post("/report", headers={"Authorization": f"Bearer {alice['token']}"}, json=p2).status_code == 200

    # Check summary for Car A: Alice today total MUST be 1800 + 3500 = 5300!
    sum_a = server_client.get(f"/api/summary?car_id={car_a['id']}", headers=ADMIN_HEADERS).json()
    assert len(sum_a["members"]) == 1
    assert sum_a["members"][0]["today"]["total"] == 5300
    assert sum_a["members"][0]["online"] is True

    # Car B is strictly isolated (Bob has 0 tokens and never sees Alice)
    sum_b = server_client.get(f"/api/summary?car_id={car_b['id']}", headers=ADMIN_HEADERS).json()
    assert len(sum_b["members"]) == 1
    assert sum_b["members"][0]["name"] == "Bob"
    assert sum_b["members"][0]["today"]["total"] == 0

    # Member /api/me returns ONLY Alice's own stats
    me = server_client.get("/api/me", headers={"Authorization": f"Bearer {alice['token']}"}).json()
    assert me["ok"] is True
    assert me["me"]["name"] == "Alice"
    assert me["me"]["today"]["total"] == 5300
    assert "Bob" not in str(me)

    # Rotating token immediately invalidates old token
    rotated = server_client.post(f"/api/admin/members/{alice['id']}/rotate-token", headers=ADMIN_HEADERS).json()
    assert rotated["token"] != alice["token"]
    assert server_client.post("/report", headers={"Authorization": f"Bearer {alice['token']}"}, json=p2).status_code == 401
    assert server_client.post("/report", headers={"Authorization": f"Bearer {rotated['token']}"}, json=p2).status_code == 200


def test_offline_batch_replay_out_of_order_no_false_rollback(server_client):
    car = server_client.post(
        "/api/admin/cars", headers=ADMIN_HEADERS, json={"name": "离线续传测试车", "tier": "5x"}
    ).json()
    mem = server_client.post(
        "/api/admin/members", headers=ADMIN_HEADERS, json={"car_id": car["id"], "name": "Charlie"}
    ).json()
    hdr = {"Authorization": f"Bearer {mem['token']}"}

    t0 = datetime.now(timezone.utc) - timedelta(minutes=30)
    # First send a newer live heartbeat (total=10000)
    assert (
        server_client.post(
            "/report",
            headers=hdr,
            json={
                "report_id": "live_latest",
                "machine": "pc1",
                "machine_id": "m1",
                "reported_at": _iso(t0 + timedelta(minutes=25)),
                "local_summary": {"session_count": 10, "total_tokens": 10000},
            },
        ).status_code
        == 200
    )

    # Now replay older offline queued heartbeats (total=4000, 6000) -> MUST NOT trigger rollback or rewind last_seen!
    batch_payload = {
        "items": [
            {
                "report_id": "q_1",
                "machine": "pc1",
                "machine_id": "m1",
                "reported_at": _iso(t0 + timedelta(minutes=5)),
                "replayed": True,
                "local_summary": {"session_count": 4, "total_tokens": 4000},
                "quota": {
                    "account_email": "c@example.com",
                    "groups": [{"name": "Gemini", "buckets": [{"window": "5h", "remaining_fraction": 0.90}]}],
                },
            },
            {
                "report_id": "q_2",
                "machine": "pc1",
                "machine_id": "m1",
                "reported_at": _iso(t0 + timedelta(minutes=15)),
                "replayed": True,
                "local_summary": {"session_count": 6, "total_tokens": 6000},
                "quota": {
                    "account_email": "c@example.com",
                    "groups": [{"name": "Gemini", "buckets": [{"window": "5h", "remaining_fraction": 0.85}]}],
                },
            },
        ]
    }
    res1 = server_client.post("/report/batch", headers=hdr, json=batch_payload).json()
    assert res1["ok"] is True
    assert res1["rollbacks_detected"] == 0
    assert res1["quota_rows"] == 2

    # Re-sending the exact same batch is 100% idempotent (0 duplicate quota rows!)
    res2 = server_client.post("/report/batch", headers=hdr, json=batch_payload).json()
    assert res2["quota_rows"] == 0

    anomalies = server_client.get(f"/api/admin/anomalies?car_id={car['id']}", headers=ADMIN_HEADERS).json()
    assert all(a["kind"] != "rollback" for a in anomalies)

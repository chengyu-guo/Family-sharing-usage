from __future__ import annotations

from datetime import datetime, timezone

ADMIN_HEADERS = {"Authorization": "Bearer test-super-secret-admin-key"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _today_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _report_usage(server_client, token: str, session_id: str, prompt: int, output: int):
    now = _now_iso()
    today = _today_str()
    return server_client.post(
        "/report",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "reported_at": now,
            "heartbeat": True,
            "sessions": [
                {
                    "session_id": session_id,
                    "source": "cli",
                    "models": {
                        "Gemini 4 Neon (High)": {
                            "prompt": prompt,
                            "output": output,
                            "cached": 0,
                            "thought": 0,
                            "steps": 1,
                        }
                    },
                    "daily": [
                        {
                            "date": today,
                            "model": "Gemini 4 Neon (High)",
                            "prompt": prompt,
                            "output": output,
                            "cached": 0,
                            "thought": 0,
                            "steps": 1,
                        }
                    ],
                    "time_buckets": [],
                    "prompt_tokens": prompt,
                    "output_tokens": output,
                    "cached_tokens": 0,
                    "thought_tokens": 0,
                    "step_count": 1,
                    "first_ts": now,
                    "last_ts": now,
                }
            ],
            "local_summary": {"session_count": 1, "total_tokens": prompt + output},
        },
    )


def test_same_car_transfer_and_public_pool_lifecycle(server_client):
    car = server_client.post(
        "/api/admin/cars",
        headers=ADMIN_HEADERS,
        json={"name": "4人共享车", "tier": "20x", "car_type": "shared"},
    ).json()
    other_car = server_client.post(
        "/api/admin/cars",
        headers=ADMIN_HEADERS,
        json={"name": "隔壁车", "tier": "5x", "car_type": "friends"},
    ).json()

    alice = server_client.post(
        "/api/admin/members",
        headers=ADMIN_HEADERS,
        json={"car_id": car["id"], "name": "Alice", "role": "owner"},
    ).json()
    bob = server_client.post(
        "/api/admin/members",
        headers=ADMIN_HEADERS,
        json={"car_id": car["id"], "name": "Bob", "role": "member"},
    ).json()
    carol = server_client.post(
        "/api/admin/members",
        headers=ADMIN_HEADERS,
        json={"car_id": car["id"], "name": "Carol", "role": "member"},
    ).json()
    dave = server_client.post(
        "/api/admin/members",
        headers=ADMIN_HEADERS,
        json={"car_id": car["id"], "name": "Dave", "role": "member"},
    ).json()
    outsider = server_client.post(
        "/api/admin/members",
        headers=ADMIN_HEADERS,
        json={"car_id": other_car["id"], "name": "Outsider", "role": "member"},
    ).json()

    # Baseline: 4 equal members => 25% each. Bob has ~40% of the car's tokens, but without quota snapshots
    # there is no pool total to compare against, so nobody is flagged (share is judged against the pool).
    assert _report_usage(server_client, alice["token"], "s-a", 30_000, 2_000).status_code == 200
    assert _report_usage(server_client, bob["token"], "s-b", 40_000, 4_000).status_code == 200
    assert _report_usage(server_client, carol["token"], "s-c", 20_000, 1_000).status_code == 200
    assert _report_usage(server_client, dave["token"], "s-d", 10_000, 0).status_code == 200

    bob_before = server_client.get("/api/me", headers={"Authorization": f"Bearer {bob['token']}"}).json()
    assert bob_before["me"]["expected_share"] == 0.25
    assert bob_before["me"]["share_exceeded"] is False
    assert bob_before["me"]["share_status"] == "no_quota"
    assert bob_before["me"]["actual_share"] is None

    # 1. Alice transfers 15% directly to Bob -> Bob expected_share becomes 40%
    tf1 = server_client.post(
        "/api/me/transfers",
        headers={"Authorization": f"Bearer {alice['token']}"},
        json={"action": "transfer", "to_member_id": bob["id"], "amount_pct": 15, "note": "本月用不完转让"},
    )
    assert tf1.status_code == 200

    alice_me = server_client.get("/api/me", headers={"Authorization": f"Bearer {alice['token']}"}).json()
    bob_me = server_client.get("/api/me", headers={"Authorization": f"Bearer {bob['token']}"}).json()
    assert alice_me["me"]["expected_share"] == 0.10
    assert alice_me["quota_pool"]["my_base_pct"] == 25.0
    assert alice_me["quota_pool"]["my_transfer_delta_pct"] == -15.0
    assert bob_me["me"]["expected_share"] == 0.40
    assert bob_me["me"]["share_exceeded"] is False

    # Privacy checks: carmates exposes only id+name; Carol does NOT see Alice->Bob private transfer
    assert all(set(c.keys()) == {"id", "name"} for c in bob_me["carmates"])
    carol_me = server_client.get("/api/me", headers={"Authorization": f"Bearer {carol['token']}"}).json()
    assert carol_me["quota_pool"]["recent_transfers"] == []

    # 2. Dave puts 12% into public pool -> public_available_pct = 12%; Carol claims 7% -> 5% left
    pub_in = server_client.post(
        "/api/me/transfers",
        headers={"Authorization": f"Bearer {dave['token']}"},
        json={"action": "to_public", "amount_pct": 12, "note": "放公共池"},
    )
    assert pub_in.status_code == 200
    assert pub_in.json()["quota_pool"]["public_available_pct"] == 12.0

    claim = server_client.post(
        "/api/me/transfers",
        headers={"Authorization": f"Bearer {carol['token']}"},
        json={"action": "claim_public", "amount_pct": 7, "note": "本周多跑些实验"},
    )
    assert claim.status_code == 200
    assert claim.json()["quota_pool"]["public_available_pct"] == 5.0

    carol_after = server_client.get("/api/me", headers={"Authorization": f"Bearer {carol['token']}"}).json()
    assert carol_after["me"]["expected_share"] == 0.32
    assert carol_after["quota_pool"]["public_available_pct"] == 5.0
    # Public pool events ARE visible to Carol
    assert len(carol_after["quota_pool"]["recent_transfers"]) == 2

    # 3. Validation / overdraft / cross-car / self-transfer rejections
    assert server_client.post(
        "/api/me/transfers",
        headers={"Authorization": f"Bearer {alice['token']}"},
        json={"action": "transfer", "to_member_id": bob["id"], "amount_pct": 20},
    ).status_code == 400
    assert server_client.post(
        "/api/me/transfers",
        headers={"Authorization": f"Bearer {carol['token']}"},
        json={"action": "claim_public", "amount_pct": 6},
    ).status_code == 400
    assert server_client.post(
        "/api/me/transfers",
        headers={"Authorization": f"Bearer {bob['token']}"},
        json={"action": "transfer", "to_member_id": bob["id"], "amount_pct": 5},
    ).status_code == 400
    assert server_client.post(
        "/api/me/transfers",
        headers={"Authorization": f"Bearer {bob['token']}"},
        json={"action": "transfer", "to_member_id": outsider["id"], "amount_pct": 5},
    ).status_code == 400

    # 4. Admin undo protection: deleting Dave's to_public (12%) while Carol already claimed 7% fails!
    pub_in_id = pub_in.json()["transfer_id"]
    claim_id = claim.json()["transfer_id"]
    assert server_client.delete(
        f"/api/admin/cars/{car['id']}/transfers/{pub_in_id}",
        headers=ADMIN_HEADERS,
    ).status_code == 400

    # Deleting Carol's claim first, then deleting Dave's to_public succeeds!
    assert server_client.delete(
        f"/api/admin/cars/{car['id']}/transfers/{claim_id}",
        headers=ADMIN_HEADERS,
    ).status_code == 200
    assert server_client.delete(
        f"/api/admin/cars/{car['id']}/transfers/{pub_in_id}",
        headers=ADMIN_HEADERS,
    ).status_code == 200

    # 5. Admin can also create transfers directly
    adm = server_client.post(
        f"/api/admin/cars/{car['id']}/transfers",
        headers=ADMIN_HEADERS,
        json={"action": "transfer", "from_member_id": dave["id"], "to_member_id": carol["id"], "amount_pct": 5},
    )
    assert adm.status_code == 200
    assert adm.json()["by_member"][str(carol["id"])]["effective_pct"] == 30.0

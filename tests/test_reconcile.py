from __future__ import annotations

from datetime import datetime, timedelta, timezone

ADMIN_HEADERS = {"Authorization": "Bearer test-super-secret-admin-key"}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def test_reconcile_detects_unreported_drop_without_ranking_suspects(server_client):
    """Quota drop with zero reported usage is flagged; no suspect scores, only factual helper coverage."""
    car = server_client.post(
        "/api/admin/cars",
        headers=ADMIN_HEADERS,
        json={"name": "对账演示车", "tier": "20x", "car_type": "shared", "alert_tolerance": 0.05},
    ).json()

    owner = server_client.post(
        "/api/admin/members",
        headers=ADMIN_HEADERS,
        json={"car_id": car["id"], "name": "车主", "role": "owner"},
    ).json()
    online_zero = server_client.post(
        "/api/admin/members",
        headers=ADMIN_HEADERS,
        json={"car_id": car["id"], "name": "小李(在线未上报)", "role": "member"},
    ).json()
    offline_suspect = server_client.post(
        "/api/admin/members",
        headers=ADMIN_HEADERS,
        json={"car_id": car["id"], "name": "小王(停了脚本)", "role": "member"},
    ).json()

    t0 = datetime.now(timezone.utc) - timedelta(minutes=20)
    t1 = t0 + timedelta(minutes=10)
    reset_t = _iso(t0 + timedelta(hours=5))

    # At t0: owner reports Gemini pool = 0.90, 小李 also sends heartbeat
    server_client.post(
        "/report",
        headers={"Authorization": f"Bearer {owner['token']}"},
        json={
            "report_id": "rec_1",
            "machine": "owner-pc",
            "machine_id": "owner-1",
            "reported_at": _iso(t0),
            "quota": {
                "account_email": "owner@example.com",
                "groups": [{"name": "Gemini", "buckets": [{"window": "5h", "remaining_fraction": 0.90, "reset_time": reset_t}]}],
            },
            "local_summary": {"session_count": 5, "total_tokens": 50000},
        },
    )
    server_client.post(
        "/report",
        headers={"Authorization": f"Bearer {online_zero['token']}"},
        json={
            "report_id": "rec_li_1",
            "machine": "li-pc",
            "machine_id": "li-1",
            "reported_at": _iso(t0 + timedelta(minutes=2)),
            "local_summary": {"session_count": 2, "total_tokens": 10000},
        },
    )

    # At t1: pool dropped sharply from 0.90 -> 0.72 (-18%) while NOBODY reported token usage!
    # 小王 never sent any heartbeat; 小李 sent heartbeat with 0 new tokens.
    server_client.post(
        "/report",
        headers={"Authorization": f"Bearer {owner['token']}"},
        json={
            "report_id": "rec_2",
            "machine": "owner-pc",
            "machine_id": "owner-1",
            "reported_at": _iso(t1),
            "quota": {
                "account_email": "owner@example.com",
                "groups": [{"name": "Gemini", "buckets": [{"window": "5h", "remaining_fraction": 0.72, "reset_time": reset_t}]}],
            },
            "local_summary": {"session_count": 5, "total_tokens": 50000},
        },
    )

    rec = server_client.get(f"/api/admin/cars/{car['id']}/reconcile?hours=24&persist=true", headers=ADMIN_HEADERS).json()
    assert rec["flagged_count"] == 1
    w = rec["flagged_windows"][0]
    assert w["anomaly_level"] == "high"
    assert abs(w["drop_fraction"] - 0.18) < 0.001
    assert w["alert_copy"] != ""

    # No suspect ranking any more; the window only states whose helper was offline
    assert "suspects" not in w
    assert w["offline_members"] == ["小王(停了脚本)"]
    assert w["coverage_complete"] is False
    assert "小王(停了脚本)" in w["alert_copy"]

    # Verify reset jump (0.72 -> 1.00) does NOT create a false anomaly
    server_client.post(
        "/report",
        headers={"Authorization": f"Bearer {owner['token']}"},
        json={
            "report_id": "rec_3",
            "machine": "owner-pc",
            "machine_id": "owner-1",
            "reported_at": _iso(t1 + timedelta(minutes=5)),
            "quota": {
                "account_email": "owner@example.com",
                "groups": [
                    {
                        "name": "Gemini",
                        "buckets": [{"window": "5h", "remaining_fraction": 1.0, "reset_time": _iso(t0 + timedelta(hours=10))}],
                    }
                ],
            },
            "local_summary": {"session_count": 5, "total_tokens": 50000},
        },
    )
    rec2 = server_client.get(f"/api/admin/cars/{car['id']}/reconcile?hours=24", headers=ADMIN_HEADERS).json()
    assert rec2["flagged_count"] == 1


def test_auto_detect_shared_vs_per_member_pool_and_multi_machine_rollback(server_client):
    car = server_client.post(
        "/api/admin/cars", headers=ADMIN_HEADERS, json={"name": "共享独立自动判别车", "tier": "20x"}
    ).json()
    m1 = server_client.post(
        "/api/admin/members", headers=ADMIN_HEADERS, json={"car_id": car["id"], "name": "成员A"}
    ).json()
    m2 = server_client.post(
        "/api/admin/members", headers=ADMIN_HEADERS, json={"car_id": car["id"], "name": "成员B"}
    ).json()

    now = datetime.now(timezone.utc) - timedelta(minutes=5)
    reset_shared = _iso(now + timedelta(hours=4))
    reset_indep_a = _iso(now + timedelta(hours=2))
    reset_indep_b = _iso(now + timedelta(hours=5))

    # Both report within 1 minute:
    # - Gemini agrees closely (0.80 vs 0.79, same reset_time) -> detected as SHARED!
    # - Claude/GPT diverges wildly (0.35 vs 0.96, different reset_time) -> detected as PER_MEMBER!
    server_client.post(
        "/report",
        headers={"Authorization": f"Bearer {m1['token']}"},
        json={
            "report_id": "pm_a1",
            "machine": "work-pc",
            "machine_id": "m_work",
            "reported_at": _iso(now),
            "quota": {
                "account_email": "a@example.com",
                "groups": [
                    {"name": "Gemini", "buckets": [{"window": "5h", "remaining_fraction": 0.80, "reset_time": reset_shared}]},
                    {"name": "Claude/GPT", "buckets": [{"window": "5h", "remaining_fraction": 0.35, "reset_time": reset_indep_a}]},
                ],
            },
            "local_summary": {"session_count": 20, "total_tokens": 200000},
        },
    )
    server_client.post(
        "/report",
        headers={"Authorization": f"Bearer {m2['token']}"},
        json={
            "report_id": "pm_b1",
            "machine": "b-pc",
            "machine_id": "m_b",
            "reported_at": _iso(now + timedelta(seconds=30)),
            "quota": {
                "account_email": "b@example.com",
                "groups": [
                    {"name": "Gemini", "buckets": [{"window": "5h", "remaining_fraction": 0.79, "reset_time": reset_shared}]},
                    {"name": "Claude/GPT", "buckets": [{"window": "5h", "remaining_fraction": 0.96, "reset_time": reset_indep_b}]},
                ],
            },
            "local_summary": {"session_count": 5, "total_tokens": 50000},
        },
    )

    summary = server_client.get(f"/api/summary?car_id={car['id']}", headers=ADMIN_HEADERS).json()
    assert summary["pool_modes"]["gemini"]["effective_mode"] == "shared"
    assert summary["pool_modes"]["claude_gpt"]["effective_mode"] == "per_member"

    # Multi-machine rollback check: Member A reporting from a SECOND laptop (fewer sessions) MUST NOT trigger rollback
    res_laptop = server_client.post(
        "/report",
        headers={"Authorization": f"Bearer {m1['token']}"},
        json={
            "report_id": "pm_a_laptop",
            "machine": "home-laptop",
            "machine_id": "m_home",
            "reported_at": _iso(now + timedelta(minutes=1)),
            "local_summary": {"session_count": 2, "total_tokens": 3000},
        },
    ).json()
    assert res_laptop["rollbacks_detected"] == 0

    # Same work-pc dropping from 20 -> 12 sessions MUST trigger rollback!
    res_rb = server_client.post(
        "/report",
        headers={"Authorization": f"Bearer {m1['token']}"},
        json={
            "report_id": "pm_a_rb",
            "machine": "work-pc",
            "machine_id": "m_work",
            "reported_at": _iso(now + timedelta(minutes=2)),
            "local_summary": {"session_count": 12, "total_tokens": 110000},
        },
    ).json()
    assert res_rb["rollbacks_detected"] == 1


def _report(client, token, **body):
    body.setdefault("local_summary", {"session_count": 1, "total_tokens": 1})
    r = client.post("/report", headers={"Authorization": f"Bearer {token}"}, json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _usage_session(sid, bucket_ts, prompt, output, cached=0):
    return {
        "session_id": sid,
        "source": "cli",
        "models": {"Gemini 4 Neon (High)": {"prompt": prompt, "output": output, "cached": cached, "steps": 1}},
        "time_buckets": [
            {"bucket_ts": bucket_ts, "pool_group": "gemini", "prompt": prompt, "output": output, "cached": cached, "steps": 1}
        ],
        "prompt_tokens": prompt,
        "output_tokens": output,
        "cached_tokens": cached,
        "step_count": 1,
        "last_ts": bucket_ts,
    }


def test_weekly_calibration_and_member_attribution(server_client):
    car = server_client.post(
        "/api/admin/cars", headers=ADMIN_HEADERS, json={"name": "家庭组", "tier": "20x", "car_type": "shared"}
    ).json()
    mom = server_client.post(
        "/api/admin/members", headers=ADMIN_HEADERS, json={"car_id": car["id"], "name": "妈妈", "role": "owner"}
    ).json()
    kid = server_client.post(
        "/api/admin/members", headers=ADMIN_HEADERS, json={"car_id": car["id"], "name": "孩子", "role": "member"}
    ).json()

    base = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(hours=3)
    base = base.replace(minute=(base.minute // 5) * 5)
    weekly_reset = _iso(base + timedelta(days=3))
    # 10 windows of 10 min. True scale: 100k effective tokens per 1% of the weekly pool.
    # mom uses 2/3 of each window's cost, kid 1/3. effective = prompt + 5*output.
    remaining = 0.80
    for i in range(11):
        t = base + timedelta(minutes=10 * i)
        for who, sid in ((mom, "m"), (kid, "k")):
            _report(server_client, who["token"], report_id=f"hb_{sid}_{i}", machine_id=sid, reported_at=_iso(t))
        _report(
            server_client, mom["token"], report_id=f"q_{i}", machine_id="m", reported_at=_iso(t),
            quota={"source": "agy_cli_usage", "sampled_at": _iso(t), "groups": [
                {"name": "Gemini Models", "buckets": [
                    {"window": "weekly", "remaining_fraction": round(remaining, 6), "reset_time": weekly_reset},
                    {"window": "5h", "remaining_fraction": 1.0, "reset_time": _iso(t + timedelta(hours=5))},
                ]}
            ]},
        )
        if i == 10:
            break
        # usage inside (t, t+10min): total 50k effective -> 0.5% drop
        bts = _iso(t + timedelta(minutes=5))
        _report(server_client, mom["token"], report_id=f"u_m_{i}", machine_id="m", reported_at=_iso(t + timedelta(minutes=6)),
                sessions=[_usage_session(f"m{i}", bts, prompt=8_333, output=5_000, cached=10)])
        _report(server_client, kid["token"], report_id=f"u_k_{i}", machine_id="k", reported_at=_iso(t + timedelta(minutes=6)),
                sessions=[_usage_session(f"k{i}", bts, prompt=4_166, output=2_500, cached=10)])
        remaining -= 0.005

    rec = server_client.get(f"/api/admin/cars/{car['id']}/reconcile?hours=24", headers=ADMIN_HEADERS).json()
    cal = rec["calibration"]["gemini"]
    assert cal["window"] == "weekly"
    assert cal["status"] == "ok"
    assert abs(cal["tokens_per_pct"] - 100_000) / 100_000 < 0.01
    assert rec["flagged_count"] == 0

    att = rec["attribution"]["gemini"]
    assert abs(att["total_drop"] - 0.05) < 1e-6
    by_name = {m["member_name"]: m for m in att["members"]}
    assert abs(by_name["妈妈"]["est_drop"] - 0.0333) < 0.001
    assert abs(by_name["孩子"]["est_drop"] - 0.0167) < 0.001
    assert abs(att["unattributed_drop"]) < 0.001

    me = server_client.get("/api/me", headers={"Authorization": f"Bearer {kid['token']}"}).json()
    assert abs(me["me"]["pool_estimate"]["gemini"]["est_drop"] - 0.0167) < 0.001

    # Personal weekly view: cost-weighted, converted to percentage points of the weekly pool
    mq = {q["canonical_group"]: q for q in me["my_quota"]}["gemini"]
    assert mq["calibration_status"] == "ok"
    assert abs(mq["my_pct"] - 1.667) < 0.02
    assert abs(mq["family_pct"] - 5.0) < 0.05
    assert abs(mq["my_share"] - 1 / 3) < 0.01
    assert abs(mq["weekly_used_pct"] - 25.0) < 1e-6  # pool started at 80% before any reported usage
    assert abs(mq["unattributed_pct"] - 20.0) < 0.05
    assert "孩子" not in str(me["my_quota"]) and "妈妈" not in str(me["my_quota"])


def test_one_sampler_per_pool_and_activity_trigger(server_client):
    car = server_client.post(
        "/api/admin/cars", headers=ADMIN_HEADERS, json={"name": "采样车", "tier": "20x", "car_type": "shared"}
    ).json()
    owner = server_client.post(
        "/api/admin/members", headers=ADMIN_HEADERS, json={"car_id": car["id"], "name": "车主", "role": "owner"}
    ).json()
    member = server_client.post(
        "/api/admin/members", headers=ADMIN_HEADERS, json={"car_id": car["id"], "name": "成员", "role": "member"}
    ).json()
    now = datetime.now(timezone.utc)

    # Member without agy CLI is never asked
    r = _report(server_client, member["token"], report_id="m1", reported_at=_iso(now), quota_capable=False)
    assert r["sample_quota"] is False and r["quota_sampler"] is False
    # Capable member becomes sampler while the owner hasn't shown up yet; no snapshot yet -> sample
    r = _report(server_client, member["token"], report_id="m2", reported_at=_iso(now), quota_capable=True)
    assert r["quota_sampler"] is True and r["sample_quota"] is True
    # Capable owner appears -> owner takes over; member is no longer asked
    r = _report(server_client, owner["token"], report_id="o1", reported_at=_iso(now), quota_capable=True)
    assert r["quota_sampler"] is True and r["sample_quota"] is True
    r = _report(server_client, member["token"], report_id="m3", reported_at=_iso(now), quota_capable=True)
    assert r["quota_sampler"] is False and r["sample_quota"] is False

    # Owner sends a snapshot -> nothing new happened -> no sample wanted
    _report(server_client, owner["token"], report_id="o2", reported_at=_iso(now), quota_capable=True,
            quota={"source": "agy_cli_usage", "sampled_at": _iso(now), "groups": [
                {"name": "Gemini Models", "buckets": [{"window": "weekly", "remaining_fraction": 0.5, "reset_time": ""}]}]})
    r = _report(server_client, owner["token"], report_id="o3", reported_at=_iso(now), quota_capable=True)
    assert r["sample_quota"] is False

    # Family activity (the other member reports usage) -> owner is asked on its next report
    _report(server_client, member["token"], report_id="m4", reported_at=_iso(now), quota_capable=True,
            sessions=[_usage_session("s1", _iso(now.replace(second=0, microsecond=0)), 1000, 100)])
    r = _report(server_client, owner["token"], report_id="o4", reported_at=_iso(now), quota_capable=True)
    assert r["sample_quota"] is True and r["quota_min_interval_sec"] == 300

    # Owner's agy breaks (e.g. logged out) -> the healthy capable member takes over
    r = _report(server_client, owner["token"], report_id="o5", reported_at=_iso(now), quota_capable=True,
                quota_error="agy /usage 失败 status=ERROR: Please sign in")
    assert r["quota_sampler"] is False
    r = _report(server_client, member["token"], report_id="m5", reported_at=_iso(now), quota_capable=True)
    assert r["quota_sampler"] is True

    summary = server_client.get(f"/api/admin/cars/{car['id']}/reconcile?hours=24", headers=ADMIN_HEADERS)
    assert summary.status_code == 200

from __future__ import annotations

from datetime import datetime, timedelta, timezone

ADMIN_HEADERS = {"Authorization": "Bearer test-super-secret-admin-key"}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _report(client, token, **body):
    body.setdefault("local_summary", {"session_count": 1, "total_tokens": 1})
    r = client.post("/report", headers={"Authorization": f"Bearer {token}"}, json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _quota(t, remaining, reset):
    return {"source": "agy_cli_usage", "sampled_at": _iso(t), "groups": [
        {"name": "Gemini Models", "buckets": [{"window": "weekly", "remaining_fraction": round(remaining, 6), "reset_time": reset}]}
    ]}


def _session(sid, bucket_ts, prompt, output):
    return {
        "session_id": sid, "source": "cli",
        "models": {"Gemini 4 Neon (High)": {"prompt": prompt, "output": output, "cached": 0, "steps": 1}},
        "time_buckets": [{"bucket_ts": bucket_ts, "pool_group": "gemini", "prompt": prompt, "output": output, "cached": 0, "steps": 1}],
        "prompt_tokens": prompt, "output_tokens": output, "cached_tokens": 0, "step_count": 1, "last_ts": bucket_ts,
    }


def _car_with_one_active_user(client):
    """4 seats (25% each); only the owner ever connects a helper, like a freshly shared car."""
    car = client.post("/api/admin/cars", headers=ADMIN_HEADERS, json={"name": "20x", "tier": "20x", "car_type": "shared"}).json()
    owner = client.post("/api/admin/members", headers=ADMIN_HEADERS, json={"car_id": car["id"], "name": "车主", "role": "owner"}).json()
    for n in ("A", "B", "C"):
        client.post("/api/admin/members", headers=ADMIN_HEADERS, json={"car_id": car["id"], "name": n, "role": "member"})
    return car, owner


def _summary(client, car):
    return client.get(f"/api/summary?car_id={car['id']}", headers=ADMIN_HEADERS).json()


def _owner_card(client, car):
    return next(m for m in _summary(client, car)["members"] if m["role"] == "owner")


def _use_pool(client, owner, base, windows, drop_per_window, weekly_reset):
    """Owner uses `drop_per_window` of the weekly pool in each 10-min window (100k effective tokens per 1%)."""
    remaining = 1.0
    eff = int(drop_per_window * 100 * 100_000)  # effective = prompt + 5 * output for Neon
    for i in range(windows + 1):
        t = base + timedelta(minutes=10 * i)
        _report(client, owner["token"], report_id=f"q{i}", machine_id="o", reported_at=_iso(t), quota=_quota(t, remaining, weekly_reset))
        if i == windows:
            break
        bts = _iso(t + timedelta(minutes=5))
        _report(client, owner["token"], report_id=f"u{i}", machine_id="o", reported_at=_iso(t + timedelta(minutes=6)),
                sessions=[_session(f"s{i}", bts, prompt=eff // 2, output=eff // 10)])
        remaining -= drop_per_window
    return remaining


def test_share_judged_against_pool_total_not_token_share(server_client):
    car, owner = _car_with_one_active_user(server_client)
    base = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(hours=3)
    base = base.replace(minute=(base.minute // 5) * 5)
    _use_pool(server_client, owner, base, windows=10, drop_per_window=0.02, weekly_reset=_iso(base + timedelta(days=5)))

    me = _owner_card(server_client, car)
    # Owner carries 100% of the car's tokens but only 20% of the pool: within a 25% share.
    assert me["share_status"] == "ok"
    g = me["share_7d"]["gemini"]
    assert abs(g["used_pct"] - 20.0) < 0.3
    assert g["capacity_pct"] == 100.0 and g["allowance_pct"] == 25.0
    assert me["share_exceeded"] is False and "份额超限" not in me["flags"]
    assert abs(me["actual_share"] - 0.20) < 0.005


def test_share_exceeded_and_early_reset_adds_to_total(server_client):
    car, owner = _car_with_one_active_user(server_client)
    base = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(hours=3)
    base = base.replace(minute=(base.minute // 5) * 5)
    reset = _iso(base + timedelta(days=5))
    remaining = _use_pool(server_client, owner, base, windows=10, drop_per_window=0.03, weekly_reset=reset)
    assert abs(remaining - 0.70) < 1e-6

    me = _owner_card(server_client, car)
    assert abs(me["share_7d"]["gemini"]["used_pct"] - 30.0) < 0.3
    assert me["share_exceeded"] is True and "份额超限" in me["flags"]

    # Pool resets 5 days ahead of schedule and refills the 30% used: the 7-day total becomes 130%,
    # so a 25% share is 32.5% and 30% used is fine again.
    t = base + timedelta(minutes=110)
    _report(server_client, owner["token"], report_id="early", machine_id="o", reported_at=_iso(t),
            quota=_quota(t, 1.0, _iso(t + timedelta(days=7))))
    s = _summary(server_client, car)
    cap = s["pool_capacity_7d"]["gemini"]
    assert cap["capacity_pct"] == 130.0 and cap["events"][0]["kind"] == "early_reset"
    me = next(m for m in s["members"] if m["role"] == "owner")
    assert me["share_7d"]["gemini"]["allowance_pct"] == 32.5
    assert me["share_exceeded"] is False


def test_regular_weekly_reset_adds_nothing(server_client):
    car, owner = _car_with_one_active_user(server_client)
    t0 = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=2)
    _report(server_client, owner["token"], report_id="a", machine_id="o", reported_at=_iso(t0),
            quota=_quota(t0, 0.40, _iso(t0 + timedelta(minutes=5))))
    t1 = t0 + timedelta(minutes=10)  # the announced reset time has passed: a scheduled reset
    _report(server_client, owner["token"], report_id="b", machine_id="o", reported_at=_iso(t1),
            quota=_quota(t1, 1.0, _iso(t0 + timedelta(days=7, minutes=5))))
    cap = _summary(server_client, car)["pool_capacity_7d"]["gemini"]
    assert cap["capacity_pct"] == 100.0 and cap["events"] == []


def test_future_client_clock_is_clamped(server_client):
    car, owner = _car_with_one_active_user(server_client)
    _report(server_client, owner["token"], report_id="f", machine_id="o",
            reported_at=_iso(datetime.now(timezone.utc) + timedelta(minutes=57)))
    me = _owner_card(server_client, car)
    assert 0 <= me["last_seen_age_sec"] < 60 and me["online"] is True


def test_small_drops_with_no_reported_usage_are_flagged(server_client):
    """0.1-0.3% drops while nobody reports anything: flagged per window and once a day in aggregate."""
    car, owner = _car_with_one_active_user(server_client)
    t0 = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=6)
    reset = _iso(t0 + timedelta(days=5))
    remaining = 1.0
    for i in range(6):
        t = t0 + timedelta(minutes=60 * i)
        _report(server_client, owner["token"], report_id=f"q{i}", machine_id="o", reported_at=_iso(t), quota=_quota(t, remaining, reset))
        remaining -= 0.003
    rec = server_client.get(f"/api/admin/cars/{car['id']}/reconcile?hours=24&persist=true", headers=ADMIN_HEADERS).json()
    levels = [w["anomaly_level"] for w in rec["windows"]]
    assert levels and all(lv == "low" for lv in levels)
    assert rec["flagged_count"] == len(levels)
    assert abs(rec["attribution"]["gemini"]["unexplained_drop"] - 0.015) < 1e-4
    anomalies = _summary(server_client, car)["open_anomalies"]
    agg = [a for a in anomalies if a["kind"] == "unreported_drop"]
    assert len(agg) == 1 and "1.5%" in agg[0]["summary"] and "A" in agg[0]["summary"]


def test_future_last_seen_already_stored_heals(server_client):
    """A last_seen stored in the future by an old server is replaced on the next report."""
    car, owner = _car_with_one_active_user(server_client)

    _report(server_client, owner["token"], report_id="x", machine_id="o")
    db = server_client.app.state.db
    with db.session() as conn:
        conn.execute("UPDATE members SET last_seen = ? WHERE id = ?", (_iso(datetime.now(timezone.utc) + timedelta(hours=1)), owner["id"]))
    assert _owner_card(server_client, car)["last_seen_age_sec"] < -3000
    _report(server_client, owner["token"], report_id="y", machine_id="o")
    assert 0 <= _owner_card(server_client, car)["last_seen_age_sec"] < 60

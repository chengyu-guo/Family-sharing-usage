from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

from app.pricing import effective_tokens, model_family, price_for
from app.reconcile import detect_drift, fit_calibration, fit_model_factors, _recency_weights

from test_reconcile import ADMIN_HEADERS, _iso, _report

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


def test_price_table_longest_match_dates_and_units():
    assert model_family("Gemini 4 Neon (XHigh)") == "Gemini 4 Neon"
    assert model_family("Gemini Pro Orchestrator (Neon)") == "Gemini Pro Orchestrator (Neon)"  # not a level
    p, known = price_for("gemini-4-hydrogen", "gemini")
    assert known and p.input == 1.5
    # Carbon doubled on 2026-12-01: old usage keeps the old price
    assert price_for("Gemini 4 Carbon (High)", "gemini", NOW - timedelta(days=10))[0].input == 2.0
    assert price_for("Gemini 4 Carbon (High)", "gemini", NOW)[0].input == 4.0
    assert price_for("Gemini 4 Carbon", "gemini", datetime(2025, 1, 1, tzinfo=timezone.utc))[0].input == 2.0
    # unknown model -> pool reference price
    p, known = price_for("Mystery 9", "claude_gpt")
    assert not known and p.input == 2.0
    # units: one new-input token of the pool's reference model
    assert effective_tokens("Gemini 4 Neon (High)", "gemini", 1000, 0, 0, 0) == 1000
    assert effective_tokens("Gemini 4 Neon", "gemini", 0, 100, 1000, 100) == 1000 * 0.05 + 200 * 5
    assert effective_tokens("Claude Opus 5.5", "claude_gpt", 1000, 0, 0, 0) == 2000


def _win(dt2, drop, model_eff, online=True):
    return {
        "dt2": dt2,
        "drop": drop,
        "model_eff": dict(model_eff),
        "total_eff": sum(model_eff.values()),
        "all_online": online,
    }


def _series(true_cost, start, n, step_min=20, mix=None, seed=1):
    """Windows whose drop is Σ true_cost[m] x list_eff[m] / 100k-per-% with a little noise."""
    rng = random.Random(seed)
    out = []
    for i in range(n):
        dt2 = start + timedelta(minutes=step_min * (i + 1))
        eff = {}
        for m in true_cost:
            share = mix(i, m) if mix else rng.random()
            if share > 0:
                eff[m] = 20_000 * share
        drop_pct = sum(true_cost[m] * e for m, e in eff.items()) / 100_000
        drop_pct *= 1 + rng.uniform(-0.03, 0.03)
        out.append(_win(dt2, drop_pct / 100.0, eff))
    return out


def test_factors_recover_relative_cost_between_models():
    # Hydrogen really costs 2x its list price relative to Neon.
    windows = _series({"Gemini 4 Neon": 1.0, "Gemini 4 Hydrogen": 2.0}, NOW - timedelta(days=2), 120)
    cal = fit_calibration(windows, NOW)
    assert cal["status"] == "ok"
    f = {m: v["factor"] for m, v in cal["models"].items()}
    assert abs(f["Gemini 4 Hydrogen"] / f["Gemini 4 Neon"] - 2.0) < 0.15
    assert all(v["status"] == "measured" for v in cal["models"].values())
    # predictions with the fitted factors match the drops
    k = cal["tokens_per_pct"]
    pred = sum(sum(f[m] * e for m, e in w["model_eff"].items()) for w in windows) / k
    actual = sum(w["drop"] for w in windows) * 100
    assert abs(pred / actual - 1) < 0.02


def test_single_model_factor_is_exactly_one_and_rare_model_stays_near_list_price():
    windows = _series({"Gemini 4 Neon": 1.0}, NOW - timedelta(days=1), 40)
    cal = fit_calibration(windows, NOW)
    assert cal["models"]["Gemini 4 Neon"]["factor"] == 1.0
    # one tiny Hydrogen request that happened to coincide with a big drop must not swing its factor
    windows.append(_win(NOW, 0.004, {"Gemini 4 Neon": 20_000, "Gemini 4 Hydrogen": 500}))
    cal = fit_calibration(windows, NOW)
    h = cal["models"]["Gemini 4 Hydrogen"]
    assert h["status"] == "list_price"
    assert 0.6 < h["factor"] / cal["models"]["Gemini 4 Neon"]["factor"] < 1.6


def test_inseparable_models_keep_list_price():
    # Neon and Hydrogen always used 1:1 (e.g. orchestrator + subagents): their ratio can't be measured.
    windows = _series(
        {"Gemini 4 Neon": 1.0, "Gemini 4 Hydrogen": 2.0}, NOW - timedelta(days=2), 120,
        mix=lambda i, m: 0.3 + 0.6 * ((i * 7919) % 13) / 13,
    )
    cal = fit_calibration(windows, NOW)
    assert {v["status"] for v in cal["models"].values()} == {"list_price"}
    f = {m: v["factor"] for m, v in cal["models"].items()}
    assert f["Gemini 4 Neon"] == f["Gemini 4 Hydrogen"] == 1.0


def test_recency_weighting_tracks_a_price_change():
    # Neon's cost per token rises 50% three days ago: old windows say 1.0, new ones 1.5.
    old = _series({"Gemini 4 Neon": 1.0, "Gemini 4 Hydrogen": 1.0}, NOW - timedelta(days=12), 300, step_min=30)
    new = _series({"Gemini 4 Neon": 1.5, "Gemini 4 Hydrogen": 1.0}, NOW - timedelta(days=3), 200, step_min=20, seed=2)
    cal = fit_calibration(old + new, NOW)
    f = {m: v["factor"] for m, v in cal["models"].items()}
    assert f["Gemini 4 Neon"] / f["Gemini 4 Hydrogen"] > 1.35


def test_drift_flags_consistent_change_but_not_one_burst():
    base = _series({"Gemini 4 Neon": 1.0}, NOW - timedelta(days=6), 250, step_min=25)
    # consistent: last 48h cost 40% more per token
    recent = _series({"Gemini 4 Neon": 1.4}, NOW - timedelta(hours=47), 100, step_min=25, seed=3)
    d = detect_drift(base + recent, NOW)
    assert d["status"] == "drift", d
    assert 1.3 < d["ratio"] < 1.5
    assert d["main_model"] == "Gemini 4 Neon"
    cal = fit_calibration(base + recent, NOW)
    assert cal["half_life_h"] == 24.0

    # unchanged pricing plus a single unreported 2% burst: not a pricing change
    normal = _series({"Gemini 4 Neon": 1.0}, NOW - timedelta(hours=47), 100, step_min=25, seed=4)
    normal[50]["drop"] += 0.02
    d = detect_drift(base + normal, NOW)
    assert d["status"] == "ok", d

    # not enough history: no verdict
    assert detect_drift(recent, NOW)["status"] == "insufficient"


def test_weights_halve_per_half_life():
    w = _recency_weights([_win(NOW, 0, {}), _win(NOW - timedelta(hours=72), 0, {})], NOW, 72.0)
    assert w[0] == 1.0 and abs(w[1] - 0.5) < 1e-9


def test_model_factors_empty_without_usage():
    assert fit_model_factors([_win(NOW, 0.01, {})], [1.0], 100_000.0) == {}


def test_end_to_end_model_buckets_drive_member_pct(server_client):
    """Two members on different models; Hydrogen truly costs 2x list. Attribution must follow cost."""
    car = server_client.post(
        "/api/admin/cars", headers=ADMIN_HEADERS, json={"name": "家", "tier": "20x", "car_type": "shared"}
    ).json()
    a = server_client.post(
        "/api/admin/members", headers=ADMIN_HEADERS, json={"car_id": car["id"], "name": "甲", "role": "owner"}
    ).json()
    b = server_client.post(
        "/api/admin/members", headers=ADMIN_HEADERS, json={"car_id": car["id"], "name": "乙", "role": "member"}
    ).json()

    base = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(hours=8)
    base = base.replace(minute=(base.minute // 5) * 5)
    reset = _iso(base + timedelta(days=3))
    rng = random.Random(7)
    remaining = 0.9
    b_true = 0.0
    n = 30
    for i in range(n + 1):
        t = base + timedelta(minutes=10 * i)
        for who, sid in ((a, "a"), (b, "b")):
            _report(server_client, who["token"], report_id=f"hb_{sid}_{i}", machine_id=sid, reported_at=_iso(t))
        _report(
            server_client, a["token"], report_id=f"q_{i}", machine_id="a", reported_at=_iso(t),
            quota={"source": "agy_cli_usage", "sampled_at": _iso(t), "groups": [
                {"name": "Gemini Models", "buckets": [
                    {"window": "weekly", "remaining_fraction": round(remaining, 6), "reset_time": reset},
                ]}
            ]},
        )
        if i == n:
            break
        bts = _iso(t + timedelta(minutes=5))
        # list-price effective: Neon prompt 1:1, Hydrogen prompt 0.5:1 (1.5/3)
        pa = int(20_000 * rng.random())
        pb = int(40_000 * rng.random())
        for who, sid, model, prompt in ((a, "a", "Gemini 4 Neon (High)", pa), (b, "b", "Gemini 4 Hydrogen (XHigh)", pb)):
            _report(server_client, who["token"], report_id=f"u_{sid}_{i}", machine_id=sid,
                    reported_at=_iso(t + timedelta(minutes=6)), sessions=[{
                        "session_id": f"{sid}{i}", "source": "cli",
                        "models": {model: {"prompt": prompt, "steps": 1}},
                        "time_buckets": [{"bucket_ts": bts, "pool_group": "gemini", "model": model,
                                          "prompt": prompt, "steps": 1}],
                        "prompt_tokens": prompt, "step_count": 1, "last_ts": bts,
                    }])
        # truth: 100k measured tokens per 1%; Hydrogen costs 2x its list price
        remaining -= (pa * 1.0 + pb * 0.5 * 2.0) / 100_000 / 100
        b_true += pb * 0.5 * 2.0 / 100_000

    rec = server_client.get(f"/api/admin/cars/{car['id']}/reconcile?hours=24", headers=ADMIN_HEADERS).json()
    cal = rec["calibration"]["gemini"]
    assert cal["status"] == "ok"
    f = {m: v["factor"] for m, v in cal["models"].items()}
    assert set(f) == {"Gemini 4 Neon", "Gemini 4 Hydrogen"}
    assert abs(f["Gemini 4 Hydrogen"] / f["Gemini 4 Neon"] - 2.0) < 0.1
    att = rec["attribution"]["gemini"]
    assert abs(att["unattributed_drop"]) < 0.002

    me = server_client.get("/api/me", headers={"Authorization": f"Bearer {b['token']}"}).json()
    mq = {q["canonical_group"]: q for q in me["my_quota"]}["gemini"]
    assert [m["model"] for m in mq["my_models"]] == ["Gemini 4 Hydrogen"]
    assert mq["pricing_drift"] is None
    assert {m["model"] for m in mq["model_factors"]} == {"Gemini 4 Neon", "Gemini 4 Hydrogen"}
    assert abs(mq["my_pct"] - b_true) / b_true < 0.05
    # member's pct ≈ their true share of the drop
    total_pct = (0.9 - remaining) * 100
    assert abs(mq["family_pct"] - total_pct) / total_pct < 0.03


def test_drift_keeps_other_models_measured_factor():
    # Before: Hydrogen costs 2x its list price relative to Neon. Last 48h: Neon itself got 40% dearer.
    base = _series({"Gemini 4 Neon": 1.0, "Gemini 4 Hydrogen": 2.0}, NOW - timedelta(days=6), 250, step_min=25)
    recent = _series(
        {"Gemini 4 Neon": 1.4, "Gemini 4 Hydrogen": 2.0}, NOW - timedelta(hours=47), 100, step_min=25, seed=5,
        mix=lambda i, m: 1.0 if m == "Gemini 4 Neon" else 0.05,
    )
    cal = fit_calibration(base + recent, NOW)
    assert cal["drift"]["status"] == "drift"
    assert "_base_models" not in cal["drift"]
    m = cal["models"]
    assert m["Gemini 4 Neon"]["status"] == "drift_adjusted"
    assert m["Gemini 4 Hydrogen"]["status"] == "measured"  # not thrown away by the short half-life
    ratio = m["Gemini 4 Hydrogen"]["factor"] / m["Gemini 4 Neon"]["factor"]
    assert abs(ratio - 2.0 / 1.4) < 0.15, ratio
    # recent drops are predicted right again
    k = cal["tokens_per_pct"]
    pred = sum(sum(m[x]["factor"] * e for x, e in w["model_eff"].items()) for w in recent) / k
    actual = sum(w["drop"] for w in recent) * 100
    assert abs(pred / actual - 1) < 0.08, pred / actual

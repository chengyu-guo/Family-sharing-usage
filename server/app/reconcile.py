from __future__ import annotations

import json
import math
import sqlite3
from bisect import bisect_left
from datetime import datetime, timedelta, timezone
from typing import Any

from .db import utc_now_iso
from .models import safe_json_loads
from .pricing import UNSPLIT_MODEL, model_family
from .pricing import effective_tokens as price_effective
from .transfers import compute_car_quota_pool


def parse_iso_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def floor_5min_iso(dt: datetime) -> str:
    minute = (dt.minute // 5) * 5
    floored = dt.astimezone(timezone.utc).replace(minute=minute, second=0, microsecond=0)
    return floored.isoformat().replace("+00:00", "Z")


def classify_model_pool(model_name: str) -> str:
    m = (model_name or "").lower()
    if any(k in m for k in ("claude", "opus", "sonnet", "haiku", "gpt", "o1-", "o3-", "o4-", "openai", "anthropic")):
        return "claude_gpt"
    if any(k in m for k in ("gemini", "flash", "neon", "carbon", "hydrogen", "argon")):
        return "gemini"
    return "other"


def canonicalize_quota_group(group_name: str) -> str:
    g = (group_name or "").lower()
    if any(k in g for k in ("claude", "gpt", "anthropic", "openai", "opus", "sonnet")):
        return "claude_gpt"
    if "gemini" in g:
        return "gemini"
    slug = "".join(ch if ch.isalnum() else "_" for ch in g).strip("_")
    return slug or "default"


def effective_tokens(prompt: int, output: int, cached: int, thought: int, pool: str = "gemini") -> float:
    """List-price effective tokens for usage with no known model (pool reference price)."""
    return price_effective(UNSPLIT_MODEL, pool, prompt, output, cached, thought)


def calc_kv_hit_rate(prompt: int, cached: int) -> float:
    denom = prompt + cached
    if cached <= 0 or denom <= 0:
        return 0.0
    return round(cached / denom, 4)


def detect_pool_modes(
    conn: sqlite3.Connection,
    car_id: int,
    overrides: dict[str, str] | None = None,
    lookback_hours: int = 48,
) -> dict[str, dict[str, Any]]:
    overrides = overrides or {}
    cutoff = (
        datetime.now(timezone.utc) - timedelta(hours=lookback_hours)
    ).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    rows = conn.execute(
        """
        SELECT member_id, canonical_group, group_name, window_name, ts, remaining_fraction, reset_time
        FROM quota_snapshots
        WHERE car_id = ? AND ts >= ?
        ORDER BY canonical_group, ts ASC
        """,
        (car_id, cutoff),
    ).fetchall()

    by_group: dict[str, list[dict[str, Any]]] = {}
    display_names: dict[str, str] = {}
    for r in rows:
        cg = r["canonical_group"]
        display_names.setdefault(cg, r["group_name"])
        by_group.setdefault(cg, []).append(dict(r))

    result: dict[str, dict[str, Any]] = {}
    all_groups = set(by_group.keys()) | set(overrides.keys())

    for cg in sorted(all_groups):
        snaps = by_group.get(cg, [])
        # Prefer 5h buckets for mode detection; fall back to any bucket
        five_h = [s for s in snaps if s["window_name"] == "5h"] or snaps
        parsed = []
        for s in five_h:
            dt = parse_iso_ts(s["ts"])
            if dt:
                parsed.append((dt, s))

        pair_count = 0
        max_diff = 0.0
        reset_mismatch = False
        distinct_members = {s["member_id"] for _, s in parsed}

        for i in range(len(parsed)):
            dt_i, si = parsed[i]
            for j in range(i + 1, len(parsed)):
                dt_j, sj = parsed[j]
                if (dt_j - dt_i).total_seconds() > 600:
                    break
                if si["member_id"] == sj["member_id"]:
                    continue
                pair_count += 1
                diff = abs(float(si["remaining_fraction"]) - float(sj["remaining_fraction"]))
                if diff > max_diff:
                    max_diff = diff
                if si["reset_time"] and sj["reset_time"] and (
                    float(si["remaining_fraction"]) < 0.99 or float(sj["remaining_fraction"]) < 0.99
                ):
                    rt_i = parse_iso_ts(si["reset_time"])
                    rt_j = parse_iso_ts(sj["reset_time"])
                    if rt_i and rt_j and abs((rt_i - rt_j).total_seconds()) > 300:
                        reset_mismatch = True

        if pair_count == 0:
            detected = "shared"
            confidence = "insufficient_data"
            reason = "仅有单成员快照，暂默认按共享池展示（有 2 人以上同时上报后自动判别）"
        elif max_diff > 0.08 or reset_mismatch:
            detected = "per_member"
            confidence = "observed"
            reason = f"同窗比对 {pair_count} 对跨成员快照，最大差值 {max_diff*100:.1f}%{'且重置时间不同' if reset_mismatch else ''}，判定为各自独立池"
        else:
            detected = "shared"
            confidence = "observed"
            reason = f"同窗比对 {pair_count} 对跨成员快照，最大差值仅 {max_diff*100:.1f}%，判定为全车共享池"

        override = overrides.get(cg, "auto")
        effective_mode = detected if override == "auto" else override
        result[cg] = {
            "canonical_group": cg,
            "display_name": display_names.get(cg, cg),
            "detected_mode": detected,
            "override_mode": override,
            "effective_mode": effective_mode,
            "confidence": confidence,
            "pair_samples": pair_count,
            "distinct_members": len(distinct_members),
            "max_diff": round(max_diff, 4),
            "reason": reason,
        }

    return result


def _upsert_anomaly(
    conn: sqlite3.Connection,
    *,
    car_id: int,
    member_id: int | None,
    dedupe_key: str,
    kind: str,
    severity: str,
    ts: str,
    window_start: str | None,
    window_end: str | None,
    group_name: str,
    drop_fraction: float | None,
    summary: str,
    details: dict[str, Any],
) -> None:
    now = utc_now_iso()
    conn.execute(
        """
        INSERT INTO anomalies (
            car_id, member_id, dedupe_key, kind, severity, ts,
            window_start, window_end, group_name, drop_fraction,
            summary, details_json, status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)
        ON CONFLICT(dedupe_key) DO UPDATE SET
            severity = excluded.severity,
            drop_fraction = excluded.drop_fraction,
            summary = excluded.summary,
            details_json = excluded.details_json
        WHERE anomalies.status = 'open'
        """,
        (
            car_id,
            member_id,
            dedupe_key,
            kind,
            severity,
            ts,
            window_start,
            window_end,
            group_name,
            drop_fraction,
            summary,
            json.dumps(details, ensure_ascii=False),
            now,
        ),
    )


# ----------------------------- Quota sampler selection -----------------------------
#
# The family quota is ONE shared pool, so one machine sampling `agy /usage` is enough.
# The server picks it among live, capable members (owner first) and only asks for a sample
# when family activity happened since the last snapshot, or the last one is over an hour old.

QUOTA_MIN_INTERVAL_SEC = 300
QUOTA_STALE_SEC = 3600


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def choose_quota_sampler(conn: sqlite3.Connection, car_id: int) -> dict[str, Any] | None:
    car = conn.execute(
        "SELECT heartbeat_interval_sec, offline_multiplier FROM cars WHERE id = ?", (car_id,)
    ).fetchone()
    if not car:
        return None
    live_sec = max(900.0, float(car["heartbeat_interval_sec"]) * float(car["offline_multiplier"]))
    cutoff = _iso(datetime.now(timezone.utc) - timedelta(seconds=live_sec))
    row = conn.execute(
        """
        SELECT id, name, quota_error FROM members
        WHERE car_id = ? AND active = 1 AND quota_capable_at IS NOT NULL AND quota_capable_at >= ?
        ORDER BY CASE WHEN COALESCE(quota_error, '') = '' THEN 0 ELSE 1 END,
                 CASE role WHEN 'owner' THEN 0 ELSE 1 END,
                 id
        LIMIT 1
        """,
        (car_id, cutoff),
    ).fetchone()
    return dict(row) if row else None


def quota_sampling_directive(conn: sqlite3.Connection, car_id: int, member_id: int) -> dict[str, Any]:
    sampler = choose_quota_sampler(conn, car_id)
    is_sampler = bool(sampler and int(sampler["id"]) == int(member_id))
    want = False
    if is_sampler:
        row = conn.execute("SELECT last_quota_received_at FROM cars WHERE id = ?", (car_id,)).fetchone()
        last = row["last_quota_received_at"] if row else None
        last_dt = parse_iso_ts(last)
        if last_dt is None or (datetime.now(timezone.utc) - last_dt).total_seconds() >= QUOTA_STALE_SEC:
            want = True
        else:
            hit = conn.execute(
                """
                SELECT 1 FROM usage_buckets
                WHERE member_id IN (SELECT id FROM members WHERE car_id = ?) AND updated_at >= ?
                LIMIT 1
                """,
                (car_id, last),
            ).fetchone()
            want = hit is not None  # >=: timestamps are second-resolution; an extra sample is free
    return {
        "sample_quota": want,
        "quota_sampler": is_sampler,
        "quota_min_interval_sec": QUOTA_MIN_INTERVAL_SEC,
    }


# ----------------------------- Calibration & attribution -----------------------------
#
# Official: "Quota is consumed proportionally to the cost of the tokens." Usage is weighted by each model's
# list price (pricing.py) and fitted against WEEKLY pool drops in windows where every active member's helper
# was online (so all usage should be reported). Windows that cross a reset are dropped.
#   1. Per model, a factor on top of its list price (fit_model_factors): weighted least squares of window
#      drops on per-model cost. A model keeps its list price until it has enough usage and its factor is
#      identifiable. Factors are normalised to a cost-weighted mean of 1 (single model: exactly 1).
#   2. One scale per pool: tokens_per_pct = Σ(factor x cost) / Σdrop%.
#   3. Recent windows weigh more (half-life CAL_HALF_LIFE_H), so a pricing change is absorbed within days.
#      detect_drift compares the last DRIFT_RECENT_H hours with what older data predicts; on a consistent
#      gap it flags a likely pricing change and the half-life drops to DRIFT_HALF_LIFE_H to adapt faster.

CALIBRATION_LOOKBACK_DAYS = 14
CAL_HALF_LIFE_H = 72.0
DRIFT_HALF_LIFE_H = 24.0
MIN_CALIBRATION_DROP = 0.02  # need ≥2% of the pool dropping in clean windows before trusting a scale
CHUNK_DROP = 0.005  # error estimate: ratio spread over consecutive chunks of ≥0.5% drop
BUCKET_HALF_SEC = 150  # usage buckets are 5-min floored; place them at their midpoint
RIDGE_PCT = 0.01  # tiny pull toward list price, for numerical stability only
MAX_REL_SE = 0.3  # a fitted factor this uncertain falls back to list price
FACTOR_MIN, FACTOR_MAX = 0.25, 4.0
MIN_WINDOW_PCT = 0.05  # floor for a window's predicted size in the 1/size regression weight
MODEL_MEASURED_EVIDENCE_PCT = 2.0  # weighted pool % a model must account for before its factor counts as measured
DRIFT_RECENT_H = 48
DRIFT_MIN_RECENT_DROP = 0.02
DRIFT_MIN_BASE_DROP = 0.03
DRIFT_MIN_REL = 0.15  # recent drops must differ from the prediction by ≥15% (or 2.5x the usual spread)
DRIFT_SPREAD_MULT = 2.5
DRIFT_ONE_MODEL_SHARE = 0.6  # when one model carries this much of the recent cost, the change is put on it
DRIFT_MIN_CHUNKS = 3
DRIFT_SAME_DIR = 0.6  # share of recent chunks that must deviate the same way (a one-off unreported burst doesn't)
SILENT_EFF_MAX = 5_000  # a window with less reported usage than this counts as "nobody reported anything"
SILENT_DROP_MIN = 0.002  # ...and a drop of at least 0.2% in it is flagged (small, steady unreported use adds up)
UNEXPLAINED_CUM_MIN = 0.01  # 1% of the pool unexplained over the period raises one anomaly per pool per day


def _reset_changed(a: str | None, b: str | None) -> bool:
    ra, rb = a or "", b or ""
    if not ra or not rb or ra == rb:
        return False
    da, db_ = parse_iso_ts(ra), parse_iso_ts(rb)
    if da and db_:
        return abs((da - db_).total_seconds()) > 300
    return True


def _load_quota_series(conn: sqlite3.Connection, car_id: int, since_iso: str) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT ts, group_name, canonical_group, window_name, remaining_fraction, reset_time
        FROM quota_snapshots WHERE car_id = ? AND ts >= ? ORDER BY ts ASC, id ASC
        """,
        (car_id, since_iso),
    ).fetchall()
    by_group: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_group.setdefault(r["canonical_group"], []).append(dict(r))

    out: dict[str, dict[str, Any]] = {}
    for cg, snaps in by_group.items():
        chosen = [s for s in snaps if s["window_name"] == "weekly"] or [s for s in snaps if s["window_name"] == "5h"] or snaps
        series: list[tuple[datetime, dict[str, Any]]] = []
        for s in chosen:
            dt = parse_iso_ts(s["ts"])
            if not dt:
                continue
            # Collapse near-simultaneous snapshots (several machines / retries); keep the lower value
            if series and (dt - series[-1][0]).total_seconds() < 45:
                if float(s["remaining_fraction"]) < float(series[-1][1]["remaining_fraction"]):
                    series[-1] = (series[-1][0], s)
                continue
            series.append((dt, s))
        out[cg] = {"group_name": chosen[-1]["group_name"], "window": chosen[0]["window_name"], "series": series}
    return out


# Personal share check (rolling 7 days): a member is over when the pool percentage they used in the last
# 7 days exceeds their share of the pool total over those 7 days. The weekly pool grants 100% per 7 days;
# a regular weekly reset just renews that rate and adds nothing. A reset before its announced time, or a
# refill without a reset, hands back extra quota, so that amount is added to the 7-day total.
SHARE_WINDOW_DAYS = 7
EARLY_RESET_GRACE_SEC = 900  # a reset within this long of its announced time is a regular one


def pool_capacity_7d(conn: sqlite3.Connection, car_id: int, now: datetime) -> dict[str, dict[str, Any]]:
    """canonical_group -> {capacity_pct, bonus_pct, events} for the weekly pools of the last 7 days."""
    since = now - timedelta(days=SHARE_WINDOW_DAYS)
    out: dict[str, dict[str, Any]] = {}
    for cg, info in _load_quota_series(conn, car_id, _iso(since - timedelta(days=1))).items():
        if info["window"] != "weekly":
            continue
        events: list[dict[str, Any]] = []
        series = info["series"]
        for (dt1, s1), (dt2, s2) in zip(series, series[1:]):
            if dt2 <= since or dt2 > now:
                continue
            r1, r2 = float(s1["remaining_fraction"]), float(s2["remaining_fraction"])
            old_reset = parse_iso_ts(s1["reset_time"])
            if old_reset is None:
                continue  # can't tell a scheduled reset from a bonus one: count nothing extra
            if _reset_changed(s1["reset_time"], s2["reset_time"]):
                if old_reset <= dt2 + timedelta(seconds=EARLY_RESET_GRACE_SEC):
                    continue  # regular weekly reset
                refill, kind = max(0.0, 1.0 - r1), "early_reset"  # an early reset refills the pool to 100%
            elif r2 - r1 > 0.005:
                refill, kind = r2 - r1, "refill"
            else:
                continue
            if refill > 0:
                events.append({"ts": s2["ts"], "kind": kind, "refill_pct": round(refill * 100.0, 2)})
        bonus = sum(e["refill_pct"] for e in events)
        out[cg] = {"capacity_pct": round(100.0 + bonus, 2), "bonus_pct": round(bonus, 2), "events": events}
    return out


def member_pool_usage_7d(
    conn: sqlite3.Connection, member_ids: list[int], calibration: dict[str, Any], now: datetime
) -> dict[int, dict[str, float]]:
    """member_id -> {canonical_group: calibrated effective tokens in the last 7 days}."""
    out: dict[int, dict[str, float]] = {}
    since = now - timedelta(days=SHARE_WINDOW_DAYS)
    for mid, dt, pool, fam, p, o, c, t in _usage_rows(conn, member_ids, _iso(since)):
        if dt > now:
            continue
        eff = calibrated_effective(calibration, fam, pool, p, o, c, t, at=dt)
        out.setdefault(mid, {})[pool] = out.setdefault(mid, {}).get(pool, 0.0) + eff
    return out


def member_share_7d(
    expected_share: float,
    member_eff: dict[str, float],
    calibration: dict[str, Any],
    capacity: dict[str, dict[str, Any]],
    pool_modes: dict[str, Any],
) -> dict[str, Any]:
    """Per shared pool: pool % used in 7 days vs expected share of the 7-day total."""
    pools: dict[str, dict[str, Any]] = {}
    for cg, cal in sorted(calibration.items()):
        if pool_modes.get(cg, {}).get("effective_mode") == "per_member":
            continue  # everyone has their own pool: nothing to share
        cap = capacity.get(cg) or {"capacity_pct": 100.0, "bonus_pct": 0.0, "events": []}
        k = cal.get("tokens_per_pct") if cal.get("status") == "ok" else None
        eff = float(member_eff.get(cg, 0.0))
        used = eff / k if k else None
        allowance = expected_share * float(cap["capacity_pct"])
        pools[cg] = {
            "group_name": cal.get("group_name") or cg,
            "effective_tokens": int(eff),
            "used_pct": round(used, 2) if used is not None else None,
            "capacity_pct": cap["capacity_pct"],
            "bonus_pct": cap["bonus_pct"],
            "allowance_pct": round(allowance, 2),
            "exceeded": bool(used is not None and expected_share > 0 and used > allowance),
        }
    measured = [v for v in pools.values() if v["used_pct"] is not None]
    return {
        "status": "ok" if measured else ("uncalibrated" if pools else "no_quota"),
        "actual_share": round(max(v["used_pct"] / v["capacity_pct"] for v in measured), 4) if measured else None,
        "exceeded": any(v["exceeded"] for v in measured),
        "pools": pools,
    }


def _usage_rows(
    conn: sqlite3.Connection, member_ids: list[int], since_iso: str, pool: str | None = None
) -> list[tuple[int, datetime, str, str, int, int, int, int]]:
    """[(member_id, bucket_ts, pool, model_family, prompt, output, cached, thought)].

    Split by model where the client reported it (model_buckets); whatever part of the pool total
    (usage_buckets) no model row covers — old clients — comes back as UNSPLIT_MODEL."""
    if not member_ids:
        return []
    ph = ",".join("?" for _ in member_ids)
    pool_sql = " AND pool_group = ?" if pool else ""
    args: tuple[Any, ...] = (*member_ids, since_iso, *((pool,) if pool else ()))
    sums = "SUM(prompt_tokens) AS p, SUM(output_tokens) AS o, SUM(cached_tokens) AS c, SUM(thought_tokens) AS t"
    rest: dict[tuple[int, str, str], list[int]] = {}
    for r in conn.execute(
        f"""SELECT member_id, bucket_ts, pool_group, {sums} FROM usage_buckets
            WHERE member_id IN ({ph}) AND bucket_ts >= ?{pool_sql} GROUP BY member_id, bucket_ts, pool_group""",
        args,
    ).fetchall():
        rest[(int(r["member_id"]), r["bucket_ts"], r["pool_group"])] = [int(r[k] or 0) for k in ("p", "o", "c", "t")]

    raw: list[tuple[int, str, str, str, list[int]]] = []
    for r in conn.execute(
        f"""SELECT member_id, bucket_ts, pool_group, model, {sums} FROM model_buckets
            WHERE member_id IN ({ph}) AND bucket_ts >= ?{pool_sql} GROUP BY member_id, bucket_ts, pool_group, model""",
        args,
    ).fetchall():
        key = (int(r["member_id"]), r["bucket_ts"], r["pool_group"])
        vals = [int(r[k] or 0) for k in ("p", "o", "c", "t")]
        raw.append((*key, model_family(r["model"]), vals))
        if key in rest:
            rest[key] = [a - b for a, b in zip(rest[key], vals)]
    for (mid, ts, pg), vals in rest.items():
        vals = [max(0, v) for v in vals]
        if any(vals):
            raw.append((mid, ts, pg, UNSPLIT_MODEL, vals))

    out: list[tuple[int, datetime, str, str, int, int, int, int]] = []
    for mid, ts, pg, fam, (p, o, c, t) in raw:
        dt = parse_iso_ts(ts)
        if dt:
            out.append((mid, dt, pg, fam, p, o, c, t))
    return out


def _load_usage(
    conn: sqlite3.Connection, member_ids: list[int], since_iso: str
) -> dict[str, list[tuple[datetime, int, str, float, int]]]:
    """pool_group -> sorted [(bucket midpoint, member_id, model_family, list-price effective, raw)]."""
    out: dict[str, list[tuple[datetime, int, str, float, int]]] = {}
    for mid, dt, pool, fam, p, o, c, t in _usage_rows(conn, member_ids, since_iso):
        eff = price_effective(fam, pool, p, o, c, t, at=dt)
        out.setdefault(pool, []).append((dt + timedelta(seconds=BUCKET_HALF_SEC), mid, fam, eff, p + o + c + t))
    for lst in out.values():
        lst.sort(key=lambda x: x[0])
    return out


def _build_windows(
    series: list[tuple[datetime, dict[str, Any]]],
    usage: list[tuple[datetime, int, str, float, int]],
    hb_by_member: dict[int, list[datetime]],
    member_ids: list[int],
    hb_pad_sec: float,
) -> list[dict[str, Any]]:
    times = [u[0] for u in usage]
    windows: list[dict[str, Any]] = []
    for (dt1, s1), (dt2, s2) in zip(series, series[1:]):
        if dt2 <= dt1:
            continue
        r1, r2 = float(s1["remaining_fraction"]), float(s2["remaining_fraction"])
        if _reset_changed(s1["reset_time"], s2["reset_time"]) or (r2 - r1) > 0.005:
            continue  # reset / refill: not usage
        member_model: dict[int, dict[str, float]] = {}
        model_eff: dict[str, float] = {}
        member_raw: dict[int, int] = {}
        for _, mid, fam, eff, raw in usage[bisect_left(times, dt1) : bisect_left(times, dt2)]:
            mm = member_model.setdefault(mid, {})
            mm[fam] = mm.get(fam, 0.0) + eff
            model_eff[fam] = model_eff.get(fam, 0.0) + eff
            member_raw[mid] = member_raw.get(mid, 0) + raw
        pad_start = dt1 - timedelta(seconds=hb_pad_sec)
        online: set[int] = set()
        for mid in member_ids:
            hbs = hb_by_member.get(mid, [])
            i = bisect_left(hbs, pad_start)
            if i < len(hbs) and hbs[i] <= dt2:
                online.add(mid)
        member_eff = {mid: sum(mm.values()) for mid, mm in member_model.items()}
        windows.append(
            {
                "s1": s1,
                "s2": s2,
                "dt1": dt1,
                "dt2": dt2,
                "drop": max(0.0, r1 - r2),
                "total_eff": sum(member_eff.values()),  # list price until _apply_factors
                "total_raw": sum(member_raw.values()),
                "member_eff": member_eff,
                "member_raw": member_raw,
                "model_eff": model_eff,
                "member_model_eff": member_model,
                "online": online,
                "all_online": bool(member_ids) and len(online) == len(member_ids),
            }
        )
    return windows


def _solve(a: list[list[float]], b: list[float]) -> list[float] | None:
    """Gauss-Jordan with partial pivoting; None if singular. Matrices here are a handful of models wide."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    tol = 1e-9 * max((abs(a[i][i]) for i in range(n)), default=0.0) or 1e-12
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        if abs(m[p][c]) < tol:
            return None
        m[c], m[p] = m[p], m[c]
        for r in range(n):
            if r != c and m[r][c]:
                f = m[r][c] / m[c][c]
                for k in range(c, n + 1):
                    m[r][k] -= f * m[c][k]
    return [m[i][n] / m[i][i] for i in range(n)]


def _recency_weights(windows: list[dict[str, Any]], now: datetime, half_life_h: float) -> list[float]:
    return [0.5 ** (max(0.0, (now - w["dt2"]).total_seconds() / 3600.0) / half_life_h) for w in windows]


def _window_cost(w: dict[str, Any], factors: dict[str, float] | None) -> float:
    if not factors:
        return w["total_eff"]
    return sum(factors.get(m, 1.0) * e for m, e in w["model_eff"].items())


def _scale(windows: list[dict[str, Any]], weights: list[float], factors: dict[str, float] | None = None) -> float | None:
    d = sum(wt * w["drop"] for w, wt in zip(windows, weights))
    e = sum(wt * _window_cost(w, factors) for w, wt in zip(windows, weights))
    return e / (d * 100.0) if d > 0 and e > 0 else None


def fit_model_factors(windows: list[dict[str, Any]], weights: list[float], k: float) -> dict[str, dict[str, Any]]:
    """model_family -> {factor, se, evidence_pct, status}. factor x list price = measured relative cost.

    Weighted least squares drop% ~ Σ factor_m x cost_m / k. A model stays at list price (factor 1 before
    normalisation) until it explains MODEL_MEASURED_EVIDENCE_PCT of the pool, or while its factor is too
    uncertain (relative SE > MAX_REL_SE, e.g. it is always used together with another model)."""
    evidence: dict[str, float] = {}
    for w, wt in zip(windows, weights):
        for m, e in w["model_eff"].items():
            evidence[m] = evidence.get(m, 0.0) + wt * e / k
    models = sorted(m for m, v in evidence.items() if v > 0)
    if not models:
        return {}
    # z: per-model predicted pool % at list price; weight 1/size because drop noise is multiplicative,
    # so a window counts in proportion to the pool % it explains.
    rows: list[tuple[dict[str, float], float, float]] = []
    for w, wt in zip(windows, weights):
        z = {m: e / k for m, e in w["model_eff"].items() if m in evidence and e > 0}
        rows.append((z, w["drop"] * 100.0, wt / max(sum(z.values()), MIN_WINDOW_PCT)))

    free = [m for m in models if evidence[m] >= MODEL_MEASURED_EVIDENCE_PCT]
    factors = {m: 1.0 for m in models}
    ses: dict[str, float | None] = {m: None for m in models}
    while free:
        idx = {m: i for i, m in enumerate(free)}
        n = len(free)
        a = [[RIDGE_PCT if i == j else 0.0 for j in range(n)] for i in range(n)]
        b = [RIDGE_PCT] * n
        for z, y, wt in rows:
            fixed = sum(v for m, v in z.items() if m not in idx)  # list-price models: offset
            zf = [(idx[m], v) for m, v in z.items() if m in idx]
            for i, vi in zf:
                b[i] += wt * vi * (y - fixed)
                for j, vj in zf:
                    a[i][j] += wt * vi * vj
        f = _solve(a, b)
        if f is None:
            break
        fit = {m: f[idx[m]] for m in free}
        pred = lambda z: sum(v * (fit.get(m, 1.0)) for m, v in z.items())  # noqa: E731
        sw = sum(wt for _, _, wt in rows)
        rss = sum(wt * (y - pred(z)) ** 2 for z, y, wt in rows)
        sigma2 = rss / max(1.0, sw - n)
        rel: dict[str, float] = {}
        a_data = [[a[i][j] - (RIDGE_PCT if i == j else 0.0) for j in range(n)] for i in range(n)]
        for m in free:
            i = idx[m]
            # SE from the data alone: the ridge would hide a direction the data can't resolve
            col = _solve(a_data, [1.0 if j == i else 0.0 for j in range(n)])
            se = math.sqrt(max(0.0, sigma2 * col[i])) if col else float("inf")
            ses[m] = se
            rel[m] = se / fit[m] if fit[m] > 0 else float("inf")
        bad = [m for m in free if rel[m] > MAX_REL_SE or not (FACTOR_MIN <= fit[m] <= FACTOR_MAX)]
        if bad:
            # Not identifiable from this data (e.g. always used together): back to list price, refit the rest.
            # All at once, so one of two inseparable models doesn't absorb the other's error.
            free = [m for m in free if m not in bad]
            continue
        factors.update(fit)
        break
    measured = set(free)
    # Normalise: cost-weighted mean factor = 1, so the pool scale keeps its meaning.
    tot = sum(evidence.values())
    mean = sum(factors[m] * evidence[m] for m in models) / tot if tot > 0 else 1.0
    mean = mean if mean > 0 else 1.0
    out: dict[str, dict[str, Any]] = {}
    for m in models:
        se = ses.get(m)
        out[m] = {
            "factor": round(factors[m] / mean, 3),
            "se": round(se / mean, 3) if (se is not None and m in measured) else None,
            "evidence_pct": round(evidence[m], 2),
            "status": "measured" if m in measured else "list_price",
        }
    return out


def _factor_map(models: dict[str, dict[str, Any]]) -> dict[str, float]:
    return {m: float(v["factor"]) for m, v in models.items()}


def _chunk_ratios(windows: list[dict[str, Any]], cost) -> list[float]:
    """drop% / predicted over consecutive chunks of ≥CHUNK_DROP actual drop."""
    out: list[float] = []
    acc_d = acc_p = 0.0
    for w in windows:
        acc_d += w["drop"]
        acc_p += cost(w)
        if acc_d >= CHUNK_DROP and acc_p > 0:
            out.append(acc_d * 100.0 / acc_p)
            acc_d = acc_p = 0.0
    return out


def _rel_spread(ratios: list[float]) -> float | None:
    if len(ratios) < 3:
        return None
    mean = sum(ratios) / len(ratios)
    if mean <= 0:
        return None
    var = sum((r - mean) ** 2 for r in ratios) / (len(ratios) - 1)
    return math.sqrt(var) / mean


def detect_drift(clean: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
    """Do the last DRIFT_RECENT_H hours cost what older data predicts? A consistent gap = pricing change."""
    cut = now - timedelta(hours=DRIFT_RECENT_H)
    base = [w for w in clean if w["dt2"] <= cut]
    recent = [w for w in clean if w["dt2"] > cut]
    res: dict[str, Any] = {
        "status": "insufficient",
        "since": _iso(cut),
        "ratio": None,
        "threshold": None,
        "chunks": 0,
        "recent_drop_pct": round(sum(w["drop"] for w in recent) * 100.0, 3),
        "main_model": None,
        "main_share": None,
    }
    if sum(w["drop"] for w in base) < DRIFT_MIN_BASE_DROP or sum(w["drop"] for w in recent) < DRIFT_MIN_RECENT_DROP:
        return res
    wb = _recency_weights(base, cut, CAL_HALF_LIFE_H)
    k0 = _scale(base, wb)
    if not k0:
        return res
    base_models = fit_model_factors(base, wb, k0)
    fb = _factor_map(base_models)
    res["_base_models"] = base_models  # popped by fit_calibration
    kb = _scale(base, wb, fb)
    if not kb:
        return res

    def pred(w: dict[str, Any]) -> float:
        return _window_cost(w, fb) / kb

    total_pred = sum(pred(w) for w in recent)
    if total_pred <= 0:
        res.update({"status": "drift", "ratio": None})  # pool drops with no reported cost at all
        return res
    ratio = sum(w["drop"] for w in recent) * 100.0 / total_pred
    spread = _rel_spread(_chunk_ratios(base, pred))
    thr = max(DRIFT_MIN_REL, DRIFT_SPREAD_MULT * spread) if spread is not None else DRIFT_MIN_REL
    chunks = _chunk_ratios(recent, pred)
    sign = 1.0 if ratio >= 1.0 else -1.0
    same = sum(1 for r in chunks if (r - 1.0) * sign > thr / 2.0)
    by_model: dict[str, float] = {}
    for w in recent:
        for m, e in w["model_eff"].items():
            by_model[m] = by_model.get(m, 0.0) + fb.get(m, 1.0) * e / kb
    main = max(by_model.items(), key=lambda kv: kv[1], default=(None, 0.0))
    flagged = (
        abs(ratio - 1.0) > thr
        and len(chunks) >= DRIFT_MIN_CHUNKS
        and same / len(chunks) >= DRIFT_SAME_DIR
    )
    res.update(
        {
            "status": "drift" if flagged else "ok",
            "ratio": round(ratio, 3),
            "threshold": round(thr, 3),
            "chunks": len(chunks),
            "main_model": main[0],
            "main_share": round(main[1] / total_pred, 3) if main[0] is not None else None,
        }
    )
    return res


def fit_calibration(windows: list[dict[str, Any]], now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    clean = [w for w in windows if w["all_online"]]
    tot_drop = sum(w["drop"] for w in clean)
    tot_eff = sum(w["total_eff"] for w in clean)
    res: dict[str, Any] = {
        "status": "insufficient",
        "tokens_per_pct": None,
        "clean_windows": len(clean),
        "clean_drop_pct": round(tot_drop * 100.0, 3),
        "chunks": 0,
        "rel_spread": None,
        "lookback_days": CALIBRATION_LOOKBACK_DAYS,
        "half_life_h": CAL_HALF_LIFE_H,
        "models": {},
        "drift": {"status": "insufficient"},
    }
    if tot_drop < MIN_CALIBRATION_DROP or tot_eff <= 0:
        return res
    drift = detect_drift(clean, now)
    base_models = drift.pop("_base_models", None)
    long_w = _recency_weights(clean, now, CAL_HALF_LIFE_H)
    k0 = _scale(clean, long_w)
    if not k0:
        return res
    if drift["status"] == "drift" and base_models is not None:
        # Keep what was measured before the change; correct only the model the change comes from.
        # (Refitting on the short half-life alone would throw away other models' measured factors.)
        models = {m: dict(v) for m, v in base_models.items()}
        for w in clean:
            for m in w["model_eff"]:
                models.setdefault(m, {"factor": 1.0, "se": None, "evidence_pct": 0.0, "status": "list_price"})
        main, share, ratio = drift.get("main_model"), drift.get("main_share") or 0.0, drift.get("ratio")
        if ratio and main in models and share >= DRIFT_ONE_MODEL_SHARE:
            adj = min(max(1.0 + (ratio - 1.0) / share, FACTOR_MIN), FACTOR_MAX)
            models[main].update({"factor": models[main]["factor"] * adj, "se": None, "status": "drift_adjusted"})
        half_life = DRIFT_HALF_LIFE_H  # pool-wide changes are absorbed by the scale
        weights = _recency_weights(clean, now, half_life)
        list_cost = sum(wt * _window_cost(w, None) for w, wt in zip(clean, weights))
        mean = sum(wt * _window_cost(w, _factor_map(models)) for w, wt in zip(clean, weights)) / list_cost if list_cost else 1.0
        for v in models.values():
            v["factor"] = round(v["factor"] / (mean or 1.0), 3)
    else:
        half_life = CAL_HALF_LIFE_H
        weights = long_w
        models = fit_model_factors(clean, weights, k0)
    factors = _factor_map(models)
    k = _scale(clean, weights, factors) or k0
    ratios = _chunk_ratios(clean, lambda w: _window_cost(w, factors) / k)
    spread = _rel_spread(ratios)
    res.update(
        {
            "status": "ok",
            "tokens_per_pct": round(k, 1),
            "chunks": len(ratios),
            "rel_spread": round(spread, 3) if spread is not None else None,
            "half_life_h": half_life,
            "models": models,
            "drift": drift,
        }
    )
    return res


def _apply_factors(windows: list[dict[str, Any]], factors: dict[str, float]) -> None:
    """Turn list-price effective tokens into measured cost (factor x list price) in place."""
    if not factors:
        return
    for w in windows:
        w["model_eff"] = {m: factors.get(m, 1.0) * e for m, e in w["model_eff"].items()}
        w["member_model_eff"] = {
            mid: {m: factors.get(m, 1.0) * e for m, e in mm.items()} for mid, mm in w["member_model_eff"].items()
        }
        w["member_eff"] = {mid: sum(mm.values()) for mid, mm in w["member_model_eff"].items()}
        w["total_eff"] = sum(w["member_eff"].values())


def calibrated_effective(
    calibration: dict[str, Any], model: str, pool: str, prompt: int, output: int, cached: int, thought: int,
    at: datetime | None = None,
) -> float:
    """List-price effective tokens x the model's measured factor (1.0 until calibrated)."""
    fam = model_family(model)
    factor = ((calibration.get(pool) or {}).get("models") or {}).get(fam, {}).get("factor", 1.0)
    return price_effective(fam, pool, prompt, output, cached, thought, at=at) * float(factor)


def _format_alert_copy(
    car_name: str,
    group_label: str,
    t1: str,
    t2: str,
    drop_pct: float,
    expected_pct: float | None,
    offline_names: list[str],
) -> str:
    explained = (
        f"按校准，同窗口上报用量只能解释 {expected_pct:.1f}%"
        if expected_pct is not None
        else "同窗口几乎没有上报用量"
    )
    offline = f"窗口内助手离线：{'、'.join(offline_names)}。\n" if offline_names else ""
    return (
        f"【{car_name} 用量对账提醒】\n"
        f"时间窗：{t1[11:16]} ~ {t2[11:16]} UTC\n"
        f"{group_label} 额度下降 {drop_pct:.1f}%，{explained}。\n"
        f"{offline}"
        f"可能有人在网页版、IDE 或没装助手的设备上用了额度，请大家自查。"
    )


def reconcile_car(
    conn: sqlite3.Connection,
    car: dict[str, Any],
    hours: int = 24,
    persist: bool = False,
) -> dict[str, Any]:
    car_id = int(car["id"])
    tolerance = float(car.get("alert_tolerance", 0.05))
    hb_interval = int(car.get("heartbeat_interval_sec", 300))
    overrides = safe_json_loads(car.get("pool_mode_overrides_json"), {})
    pool_modes = detect_pool_modes(conn, car_id, overrides=overrides, lookback_hours=max(48, hours))

    now = datetime.now(timezone.utc)
    since_period = now - timedelta(hours=hours)
    since_load = min(since_period, now - timedelta(days=CALIBRATION_LOOKBACK_DAYS))
    pad = timedelta(minutes=30)

    members = [
        dict(r)
        for r in conn.execute(
            "SELECT id, name, role, last_seen FROM members WHERE car_id = ? AND active = 1 ORDER BY id", (car_id,)
        ).fetchall()
    ]
    member_map = {int(m["id"]): m for m in members}
    member_ids = list(member_map.keys())
    # Coverage for calibration: members who never connected a helper can't be "online", so they would keep
    # every window from counting as clean forever. Their usage (web / IDE) shows up as unattributed instead.
    coverage_ids = [mid for mid in member_ids if member_map[mid].get("last_seen")]

    hb_by_member: dict[int, list[datetime]] = {}
    for h in conn.execute(
        "SELECT member_id, ts FROM heartbeats WHERE car_id = ? AND ts >= ? ORDER BY ts ASC",
        (car_id, _iso(since_load - pad)),
    ).fetchall():
        dt = parse_iso_ts(h["ts"])
        if dt:
            hb_by_member.setdefault(int(h["member_id"]), []).append(dt)
    for lst in hb_by_member.values():
        lst.sort()

    usage_by_pool = _load_usage(conn, member_ids, _iso(since_load - pad))
    series_by_group = _load_quota_series(conn, car_id, _iso(since_load))
    hb_pad_sec = float(max(hb_interval, 300))

    windows_report: list[dict[str, Any]] = []
    flagged_windows: list[dict[str, Any]] = []
    calibration: dict[str, dict[str, Any]] = {}
    attribution: dict[str, dict[str, Any]] = {}

    for cg, info in series_by_group.items():
        group_label = pool_modes.get(cg, {}).get("display_name") or info["group_name"]
        windows = _build_windows(info["series"], usage_by_pool.get(cg, []), hb_by_member, coverage_ids, hb_pad_sec)
        cal = fit_calibration(windows, now)
        calibration[cg] = {
            **cal,
            "window": info["window"],
            "group_name": group_label,
            "never_connected": [member_map[m]["name"] for m in member_ids if m not in coverage_ids],
        }
        _apply_factors(windows, _factor_map(cal["models"]))
        k = cal["tokens_per_pct"]
        drift = cal["drift"]
        if persist and drift.get("status") == "drift":
            ratio = drift.get("ratio")
            main = drift.get("main_model")
            change = (
                f"近 {DRIFT_RECENT_H} 小时额度下降是按此前校准预测的 {ratio:.2f} 倍" if ratio else "近期额度下降找不到对应用量"
            )
            _upsert_anomaly(
                conn,
                car_id=car_id,
                member_id=None,
                dedupe_key=f"drift:{car_id}:{cg}:{now.strftime('%Y-%m-%d')}",
                kind="pricing_drift",
                severity="medium",
                ts=_iso(now),
                window_start=drift.get("since"),
                window_end=_iso(now),
                group_name=group_label,
                drop_fraction=round(drift.get("recent_drop_pct", 0.0) / 100.0, 4),
                summary=(
                    f"{group_label} 计费可能有变化：{change}"
                    f"{'，主要来自 ' + (main or '未分模型用量') if main is not None else ''}。"
                    f"校准已改为更看重最近 {int(DRIFT_HALF_LIFE_H)} 小时的数据。"
                ),
                details=drift,
            )

        period = [w for w in windows if w["dt2"] > since_period]
        total_drop = sum(w["drop"] for w in period)
        eff_by_member: dict[int, float] = {}
        raw_by_member: dict[int, int] = {}
        for w in period:
            for mid, eff in w["member_eff"].items():
                eff_by_member[mid] = eff_by_member.get(mid, 0.0) + eff
            for mid, raw in w["member_raw"].items():
                raw_by_member[mid] = raw_by_member.get(mid, 0) + raw
        member_rows = []
        for mid in member_ids:
            eff = eff_by_member.get(mid, 0.0)
            member_rows.append(
                {
                    "member_id": mid,
                    "member_name": member_map[mid]["name"],
                    "reported_tokens": raw_by_member.get(mid, 0),
                    "effective_tokens": int(eff),
                    "est_drop": round(eff / k / 100.0, 5) if k else None,
                }
            )
        explained = sum(r["est_drop"] for r in member_rows if r["est_drop"] is not None) if k else None
        attribution[cg] = {
            "group_name": group_label,
            "window": info["window"],
            "hours": hours,
            "total_drop": round(total_drop, 5),
            "explained_drop": round(explained, 5) if explained is not None else None,
            "unattributed_drop": round(total_drop - explained, 5) if explained is not None else None,
            "rel_spread": cal["rel_spread"],
            "members": member_rows,
        }

        unexplained_sum = 0.0
        unexplained_windows = 0
        unexplained_offline: set[str] = set()
        for w in period:
            drop = w["drop"]
            total_eff = w["total_eff"]
            if drop <= 0 and total_eff <= 0:
                continue
            expected = (total_eff / k) / 100.0 if k else None
            level = None
            reason = ""
            silent = total_eff < SILENT_EFF_MAX
            if drop >= max(0.03, tolerance) and silent:
                level = "high"
                reason = f"额度下降 {drop*100:.1f}%，但同窗口内几乎没有上报用量（{int(total_eff):,} 等效 tokens）"
            elif expected is not None and (drop - expected) > tolerance:
                level = "medium"
                reason = (
                    f"额度下降 {drop*100:.1f}%，按校准上报用量只对应 {expected*100:.1f}%"
                    f"（差额 {(drop - expected)*100:.1f}%）"
                )
            elif drop >= SILENT_DROP_MIN and silent:
                level = "low"
                reason = f"额度下降 {drop*100:.1f}%，同窗口内没有任何上报用量（没装助手的设备、网页版或 IDE 在用）"
            offline_names = [member_map[m]["name"] for m in member_ids if m not in w["online"]]
            unexplained = drop if silent else (max(0.0, drop - expected) if expected is not None else 0.0)
            if unexplained > 0:
                unexplained_sum += unexplained
                unexplained_windows += 1
                unexplained_offline.update(offline_names)
            entry = {
                "canonical_group": cg,
                "group_name": group_label,
                "window": info["window"],
                "window_start": w["s1"]["ts"],
                "window_end": w["s2"]["ts"],
                "start_remaining": round(float(w["s1"]["remaining_fraction"]), 4),
                "end_remaining": round(float(w["s2"]["remaining_fraction"]), 4),
                "drop_fraction": round(drop, 4),
                "reported_tokens": int(w["total_raw"]),
                "reported_effective_tokens": int(total_eff),
                "expected_drop_fraction": round(expected, 4) if expected is not None else None,
                "unattributed_drop": round(drop - expected, 4) if expected is not None else None,
                "coverage_complete": w["all_online"] and len(coverage_ids) == len(member_ids),
                "offline_members": offline_names,
                "anomaly_level": level,
                "anomaly_reason": reason,
                "alert_copy": (
                    _format_alert_copy(
                        car["name"], group_label, w["s1"]["ts"], w["s2"]["ts"], drop * 100.0,
                        expected * 100.0 if expected is not None else None, offline_names,
                    )
                    if level
                    else ""
                ),
            }
            windows_report.append(entry)
            if level:
                flagged_windows.append(entry)
                if persist and level != "low":  # small silent drops are reported once per day in aggregate below
                    _upsert_anomaly(
                        conn,
                        car_id=car_id,
                        member_id=None,
                        dedupe_key=f"drop:{car_id}:{cg}:all:{w['s1']['ts']}:{w['s2']['ts']}",
                        kind="unreported_drop",
                        severity=level,
                        ts=w["s2"]["ts"],
                        window_start=w["s1"]["ts"],
                        window_end=w["s2"]["ts"],
                        group_name=group_label,
                        drop_fraction=round(drop, 4),
                        summary=reason,
                        details={
                            "reported_tokens": int(w["total_raw"]),
                            "reported_effective_tokens": int(total_eff),
                            "expected_drop_fraction": entry["expected_drop_fraction"],
                            "offline_members": offline_names,
                            "alert_copy": entry["alert_copy"],
                        },
                    )

        attribution[cg]["unexplained_drop"] = round(unexplained_sum, 5)
        if persist and unexplained_sum >= UNEXPLAINED_CUM_MIN:
            who = "、".join(sorted(unexplained_offline))
            _upsert_anomaly(
                conn,
                car_id=car_id,
                member_id=None,
                dedupe_key=f"unexplained:{car_id}:{cg}:{now.strftime('%Y-%m-%d')}",
                kind="unreported_drop",
                severity="high" if unexplained_sum >= 0.05 else "medium",
                ts=_iso(now),
                window_start=_iso(since_period),
                window_end=_iso(now),
                group_name=group_label,
                drop_fraction=round(unexplained_sum, 4),
                summary=(
                    f"{group_label} 近 {hours} 小时有 {unexplained_windows} 个时间窗的掉额找不到上报用量，"
                    f"累计 {unexplained_sum*100:.1f}%"
                    + (f"；这些时段助手不在线：{who}" if who else "")
                ),
                details={"windows": unexplained_windows, "offline_members": sorted(unexplained_offline)},
            )

    windows_report.sort(key=lambda x: x["window_end"], reverse=True)
    flagged_windows.sort(key=lambda x: x["window_end"], reverse=True)

    return {
        "car_id": car_id,
        "car_name": car["name"],
        "hours": hours,
        "pool_modes": pool_modes,
        "calibration": calibration,
        "attribution": attribution,
        "window_count": len(windows_report),
        "flagged_count": len(flagged_windows),
        "flagged_windows": flagged_windows[:50],
        "windows": windows_report[:100],
    }


def compute_car_summary(conn: sqlite3.Connection, car: dict[str, Any], days: int = 7) -> dict[str, Any]:
    car_id = int(car["id"])
    now_dt = datetime.now(timezone.utc)
    today_str = now_dt.strftime("%Y-%m-%d")
    start_days_str = (now_dt - timedelta(days=max(1, days) - 1)).strftime("%Y-%m-%d")
    hb_interval = int(car.get("heartbeat_interval_sec", 300))
    offline_sec = hb_interval * float(car.get("offline_multiplier", 2.5))
    overrides = safe_json_loads(car.get("pool_mode_overrides_json"), {})
    pool_modes = detect_pool_modes(conn, car_id, overrides=overrides)
    rec = reconcile_car(conn, car, hours=max(24, days * 24), persist=False)
    pool_estimate_by_member: dict[int, dict[str, Any]] = {}
    for cg, att in rec["attribution"].items():
        for row in att["members"]:
            pool_estimate_by_member.setdefault(int(row["member_id"]), {})[cg] = {
                "group_name": att["group_name"],
                "effective_tokens": row["effective_tokens"],
                "est_drop": row["est_drop"],
            }

    members = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM members WHERE car_id = ? ORDER BY role DESC, id ASC",
            (car_id,),
        ).fetchall()
    ]

    # Pre-fetch per-member usage from session_daily_usage (authoritative, never clobbered!)
    member_ids = [int(m["id"]) for m in members]
    daily_rows: list[dict[str, Any]] = []
    machine_rows: list[dict[str, Any]] = []
    open_anomaly_rows: list[dict[str, Any]] = []

    if member_ids:
        ph = ",".join("?" for _ in member_ids)
        daily_rows = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT member_id, date, model,
                       SUM(prompt_tokens) AS prompt,
                       SUM(output_tokens) AS output,
                       SUM(cached_tokens) AS cached,
                       SUM(thought_tokens) AS thought,
                       SUM(steps) AS steps
                FROM session_daily_usage
                WHERE member_id IN ({ph})
                GROUP BY member_id, date, model
                """,
                tuple(member_ids),
            ).fetchall()
        ]
        machine_rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM member_machines WHERE member_id IN ({ph})",
                tuple(member_ids),
            ).fetchall()
        ]

    open_anomaly_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM anomalies WHERE car_id = ? AND status = 'open' ORDER BY ts DESC LIMIT 50",
            (car_id,),
        ).fetchall()
    ]

    # Latest quota snapshots per (canonical_group, window_name)
    latest_snaps = [
        dict(r)
        for r in conn.execute(
            """
            SELECT q.*
            FROM quota_snapshots q
            INNER JOIN (
                SELECT canonical_group, window_name, MAX(id) AS max_id
                FROM quota_snapshots
                WHERE car_id = ?
                GROUP BY canonical_group, window_name
            ) latest ON q.id = latest.max_id
            ORDER BY q.canonical_group, q.window_name
            """,
            (car_id,),
        ).fetchall()
    ]

    # Latest quota per member (useful when a group is per_member)
    per_member_snaps = [
        dict(r)
        for r in conn.execute(
            """
            SELECT q.*
            FROM quota_snapshots q
            INNER JOIN (
                SELECT member_id, canonical_group, window_name, MAX(id) AS max_id
                FROM quota_snapshots
                WHERE car_id = ?
                GROUP BY member_id, canonical_group, window_name
            ) latest ON q.id = latest.max_id
            """,
            (car_id,),
        ).fetchall()
    ]
    snaps_by_member: dict[int, list[dict[str, Any]]] = {}
    for s in per_member_snaps:
        snaps_by_member.setdefault(int(s["member_id"]), []).append(
            {
                "canonical_group": s["canonical_group"],
                "group_name": s["group_name"],
                "window": s["window_name"],
                "remaining_fraction": s["remaining_fraction"],
                "reset_time": s["reset_time"],
                "ts": s["ts"],
            }
        )

    # Aggregate daily stats per member
    active_members = [m for m in members if int(m["active"]) == 1]
    total_weight = sum(float(m["share_weight"]) for m in active_members) if car.get("share_mode") == "weighted" else float(len(active_members))
    total_weight = max(total_weight, 1.0)

    by_member_daily: dict[int, list[dict[str, Any]]] = {}
    for dr in daily_rows:
        by_member_daily.setdefault(int(dr["member_id"]), []).append(dr)

    by_member_machines: dict[int, list[dict[str, Any]]] = {}
    for mr in machine_rows:
        by_member_machines.setdefault(int(mr["member_id"]), []).append(mr)

    anomalies_by_member: dict[int, list[dict[str, Any]]] = {}
    for an in open_anomaly_rows:
        if an["member_id"] is not None:
            anomalies_by_member.setdefault(int(an["member_id"]), []).append(an)

    member_cards: list[dict[str, Any]] = []

    # First compute per-member stats
    temp_stats: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for m in members:
        mid = int(m["id"])
        rows = by_member_daily.get(mid, [])
        today = {"prompt": 0, "output": 0, "cached": 0, "thought": 0, "steps": 0, "total": 0, "effective": 0.0}
        period = {"prompt": 0, "output": 0, "cached": 0, "thought": 0, "steps": 0, "total": 0, "effective": 0.0}
        all_time = {"prompt": 0, "output": 0, "cached": 0, "thought": 0, "steps": 0, "total": 0, "effective": 0.0}
        models_period: dict[str, dict[str, int]] = {}
        daily_series: dict[str, int] = {}

        for r in rows:
            p, o, c, th, st = int(r["prompt"]), int(r["output"]), int(r["cached"]), int(r["thought"]), int(r["steps"])
            tot = p + o + c + th
            eff = calibrated_effective(
                rec["calibration"], r["model"], classify_model_pool(r["model"]), p, o, c, th, at=parse_iso_ts(r["date"])
            )

            all_time["prompt"] += p
            all_time["output"] += o
            all_time["cached"] += c
            all_time["thought"] += th
            all_time["steps"] += st
            all_time["total"] += tot
            all_time["effective"] += eff

            if r["date"] >= start_days_str:
                period["prompt"] += p
                period["output"] += o
                period["cached"] += c
                period["thought"] += th
                period["steps"] += st
                period["total"] += tot
                period["effective"] += eff
                daily_series[r["date"]] = daily_series.get(r["date"], 0) + tot
                md = models_period.setdefault(
                    r["model"], {"prompt": 0, "output": 0, "cached": 0, "thought": 0, "total": 0, "steps": 0}
                )
                md["prompt"] += p
                md["output"] += o
                md["cached"] += c
                md["thought"] += th
                md["total"] += tot
                md["steps"] += st

            if r["date"] == today_str:
                today["prompt"] += p
                today["output"] += o
                today["cached"] += c
                today["thought"] += th
                today["steps"] += st
                today["total"] += tot
                today["effective"] += eff


        temp_stats.append(
            (
                m,
                {
                    "today": today,
                    "period": period,
                    "all_time": all_time,
                    "models_period": models_period,
                    "daily_series": daily_series,
                },
            )
        )

    quota_pool = compute_car_quota_pool(conn, car, members)
    capacity_7d = pool_capacity_7d(conn, car_id, now_dt)
    usage_7d = member_pool_usage_7d(conn, member_ids, rec["calibration"], now_dt)
    online_count = 0
    for m, st in temp_stats:
        mid = int(m["id"])
        last_dt = parse_iso_ts(m.get("last_seen"))
        age_sec = (now_dt - last_dt).total_seconds() if last_dt else None
        is_online = bool(age_sec is not None and age_sec <= offline_sec)
        if is_online and int(m["active"]) == 1:
            online_count += 1

        weight = float(m["share_weight"]) if car.get("share_mode") == "weighted" else 1.0
        base_share = (weight / total_weight) if int(m["active"]) == 1 and total_weight > 0 else 0.0
        pool_entry = quota_pool["by_member"].get(mid)
        transfer_delta_pct = float(pool_entry["delta_pct"]) if pool_entry else 0.0
        expected_share = max(0.0, round(pool_entry["effective_pct"] / 100.0, 4)) if pool_entry else round(base_share, 4)
        share = member_share_7d(
            expected_share if int(m["active"]) == 1 else 0.0,
            usage_7d.get(mid, {}),
            rec["calibration"],
            capacity_7d,
            pool_modes,
        )
        actual_share = share["actual_share"]  # max over pools of (7-day pool % used / 7-day pool total)
        share_exceeded = share["exceeded"]

        flags: list[str] = []
        if int(m["active"]) == 1 and not is_online and car.get("car_type") != "web":
            flags.append("心跳离线" if last_dt else "尚未接入")
        if share_exceeded:
            flags.append("份额超限")
        for an in anomalies_by_member.get(mid, []):
            if an["kind"] in ("rollback", "session_rollback") and "疑似删库回退" not in flags:
                flags.append("疑似删库回退")

        member_cards.append(
            {
                "id": mid,
                "car_id": car_id,
                "name": m["name"],
                "role": m["role"],
                "active": bool(m["active"]),
                "share_weight": float(m["share_weight"]),
                "last_seen": m["last_seen"],
                "last_seen_age_sec": int(age_sec) if age_sec is not None else None,
                "online": is_online,
                "last_machine": m["last_machine"] or "",
                "last_account_email": m["last_account_email"] or "",
                "machines": by_member_machines.get(mid, []),
                "today": {**st["today"], "effective": int(st["today"]["effective"])},
                "period": {**st["period"], "effective": int(st["period"]["effective"])},
                "all_time": {**st["all_time"], "effective": int(st["all_time"]["effective"])},
                "kv_hit_rate": calc_kv_hit_rate(st["period"]["prompt"], st["period"]["cached"]),
                "models": st["models_period"],
                "daily_series": st["daily_series"],
                "base_share": round(base_share, 4),
                "transfer_delta_pct": round(transfer_delta_pct, 2),
                "expected_share": round(expected_share, 4),
                "actual_share": actual_share,
                "share_exceeded": share_exceeded,
                "share_status": share["status"],
                "share_7d": share["pools"],
                "quota": snaps_by_member.get(mid, []),
                "pool_estimate": pool_estimate_by_member.get(mid, {}),
                "flags": flags,
            }
        )

    # Pool timeline for the chart: the weekly bucket (what calibration uses), 5h only as fallback
    chart_cutoff = (now_dt - timedelta(days=max(1, days))).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    hist_rows = [
        dict(r)
        for r in conn.execute(
            """
            SELECT ts, canonical_group, group_name, window_name, remaining_fraction, member_id
            FROM quota_snapshots
            WHERE car_id = ? AND ts >= ?
            ORDER BY ts ASC
            """,
            (car_id, chart_cutoff),
        ).fetchall()
    ]
    weekly_groups = {r["canonical_group"] for r in hist_rows if r["window_name"] == "weekly"}
    pool_history = [
        r for r in hist_rows
        if (r["window_name"] == "weekly") or (r["window_name"] == "5h" and r["canonical_group"] not in weekly_groups)
    ]
    sampler = choose_quota_sampler(conn, car_id)
    sampler_errors = [
        {"member_id": int(r["id"]), "member_name": r["name"], "error": r["quota_error"]}
        for r in conn.execute(
            "SELECT id, name, quota_error FROM members WHERE car_id = ? AND COALESCE(quota_error, '') != ''",
            (car_id,),
        ).fetchall()
    ]

    return {
        "car": {
            **car,
            "pool_mode_overrides": overrides,
        },
        "days": days,
        "online_count": online_count,
        "active_member_count": len(active_members),
        "open_anomaly_count": len(open_anomaly_rows),
        "pool_modes": pool_modes,
        "latest_quota": [
            {
                "canonical_group": s["canonical_group"],
                "group_name": s["group_name"],
                "window": s["window_name"],
                "remaining_fraction": s["remaining_fraction"],
                "reset_time": s["reset_time"],
                "disabled": bool(s["disabled"]),
                "prompt_credits": s["prompt_credits"],
                "flow_credits": s["flow_credits"],
                "ts": s["ts"],
                "mode": pool_modes.get(s["canonical_group"], {}).get("effective_mode", "shared"),
            }
            for s in latest_snaps
        ],
        "pool_history": pool_history[-600:],
        "calibration": rec["calibration"],
        "attribution": rec["attribution"],
        "pool_capacity_7d": capacity_7d,
        "quota_pool": {
            "period": quota_pool["period"],
            "public_available_pct": quota_pool["public_available_pct"],
            "public_total_in_pct": quota_pool["public_total_in_pct"],
            "public_total_claimed_pct": quota_pool["public_total_claimed_pct"],
            "transfers": quota_pool["transfers"],
        },
        "quota_sampler": {
            "member_id": int(sampler["id"]) if sampler else None,
            "member_name": sampler["name"] if sampler else None,
            "last_quota_received_at": car.get("last_quota_received_at"),
            "errors": sampler_errors,
        },
        "members": member_cards,
        "open_anomalies": [
            {
                **a,
                "details": safe_json_loads(a.get("details_json"), {}),
            }
            for a in open_anomaly_rows
        ],
    }


def compute_member_pool_view(
    conn: sqlite3.Connection, member_id: int, summary: dict[str, Any]
) -> list[dict[str, Any]]:
    """This member's slice of each pool's CURRENT weekly window (since the last weekly reset).

    Raw token counts are dominated by cheap cache reads, so everything is cost-weighted
    (effective_tokens) and, once calibrated, converted to percentage points of the weekly pool.
    Only aggregates are exposed besides the member's own numbers — never another member's usage.
    """
    now = datetime.now(timezone.utc)
    calibration = summary.get("calibration") or {}
    active_ids = [int(m["id"]) for m in summary.get("members", []) if m.get("active")]
    ids = sorted(set(active_ids) | {int(member_id)})
    my_card = next((m for m in summary.get("members", []) if int(m["id"]) == int(member_id)), None) or {}
    my_share_7d = my_card.get("share_7d") or {}

    by_cg: dict[str, dict[str, dict[str, Any]]] = {}
    for q in summary.get("latest_quota", []):
        by_cg.setdefault(q["canonical_group"], {})[q["window"]] = q

    out: list[dict[str, Any]] = []
    for cg, wins in sorted(by_cg.items()):
        wk = wins.get("weekly")
        h5 = wins.get("5h")
        start = now - timedelta(days=7)
        reset_dt = parse_iso_ts(wk.get("reset_time")) if wk else None
        if reset_dt and reset_dt > now:  # stale snapshots (reset already passed) fall back to rolling 7d
            start = max(start, reset_dt - timedelta(days=7))
        my_eff = fam_eff = 0.0
        my_models: dict[str, float] = {}
        for mid, dt, pool, fam, p, o, c, t in _usage_rows(conn, ids, _iso(start), pool=cg):
            eff = calibrated_effective(calibration, fam, pool, p, o, c, t, at=dt)
            if mid == int(member_id):
                my_eff += eff
                my_models[fam] = my_models.get(fam, 0.0) + eff
            if mid in active_ids:
                fam_eff += eff

        cal = calibration.get(cg) or {}
        k = cal.get("tokens_per_pct") if cal.get("status") == "ok" else None
        used_pct = round((1.0 - float(wk["remaining_fraction"])) * 100.0, 2) if wk else None
        my_pct = round(my_eff / k, 2) if k else None
        fam_pct = round(fam_eff / k, 2) if k else None
        drift = cal.get("drift") or {}
        out.append(
            {
                "canonical_group": cg,
                "group_name": (wk or h5 or {}).get("group_name") or cg,
                "window_start": _iso(start),
                "weekly_reset_time": wk.get("reset_time") if wk else None,
                "weekly_remaining_pct": round(float(wk["remaining_fraction"]) * 100.0, 2) if wk else None,
                "weekly_used_pct": used_pct,
                "h5_remaining_pct": round(float(h5["remaining_fraction"]) * 100.0, 2) if h5 else None,
                "h5_reset_time": h5.get("reset_time") if h5 else None,
                "my_effective": int(my_eff),
                "family_effective": int(fam_eff),
                "my_share": round(my_eff / fam_eff, 4) if fam_eff > 0 else None,
                "tokens_per_pct": k,
                "calibration_status": cal.get("status") or "no_quota_series",
                "calibration_rel_spread": cal.get("rel_spread"),
                "my_pct": my_pct,
                "family_pct": fam_pct,
                "unattributed_pct": round(used_pct - fam_pct, 2) if (used_pct is not None and fam_pct is not None) else None,
                # Personal share check over the rolling 7 days (what 份额超限 is judged on)
                "share_7d_used_pct": (my_share_7d.get(cg) or {}).get("used_pct"),
                "share_7d_allowance_pct": (my_share_7d.get(cg) or {}).get("allowance_pct"),
                "share_7d_capacity_pct": (my_share_7d.get(cg) or {}).get("capacity_pct"),
                "share_7d_exceeded": bool((my_share_7d.get(cg) or {}).get("exceeded")),
                "my_models": [
                    {"model": m or "未分模型", "effective": int(e), "pct": round(e / k, 2) if k else None}
                    for m, e in sorted(my_models.items(), key=lambda kv: -kv[1])
                    if e >= 1
                ],
                "model_factors": [
                    {"model": m or "未分模型", **v}
                    for m, v in sorted((cal.get("models") or {}).items(), key=lambda kv: -kv[1]["evidence_pct"])
                ],
                "pricing_drift": (
                    {"ratio": drift.get("ratio"), "since": drift.get("since"), "main_model": drift.get("main_model")}
                    if drift.get("status") == "drift"
                    else None
                ),
            }
        )
    return out

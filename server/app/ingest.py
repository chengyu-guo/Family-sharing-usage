from __future__ import annotations

import json
import sqlite3
from typing import Any

from .db import utc_now_iso
from .models import ReportPayload
from .reconcile import (
    canonicalize_quota_group,
    classify_model_pool,
    floor_5min_iso,
    parse_iso_ts,
    quota_sampling_directive,
    reconcile_car,
)


def ingest_report(
    conn: sqlite3.Connection,
    member_ctx: dict[str, Any],
    payload: ReportPayload,
    run_reconcile: bool = True,
) -> dict[str, Any]:
    member_id = int(member_ctx["id"])
    car_id = int(member_ctx["car_id"])
    now_iso = utc_now_iso()
    now_dt = parse_iso_ts(now_iso)
    report_dt = parse_iso_ts(payload.reported_at) or now_dt
    # Never accept a client time later than the server's: a client clock that runs ahead would show
    # "-3427 秒前" and keep the member online (and its quota snapshots in the future) for too long.
    if report_dt and now_dt and report_dt > now_dt:
        report_dt = now_dt
    report_ts = report_dt.isoformat().replace("+00:00", "Z") if report_dt else now_iso

    hostname = (payload.machine or "").strip()
    machine_id = (payload.machine_id or hostname or "default").strip()
    account_email = (payload.quota.account_email if payload.quota else "") or ""
    report_id = (payload.report_id or "").strip() or None

    # 1. Machine-level rollback detection (safe against out-of-order offline replays!)
    prev_machine = conn.execute(
        "SELECT last_seen, last_session_count, last_total_tokens FROM member_machines WHERE member_id = ? AND machine_id = ?",
        (member_id, machine_id),
    ).fetchone()

    rollbacks_detected = 0
    is_newer_or_equal = True
    if prev_machine is not None:
        prev_dt = parse_iso_ts(prev_machine["last_seen"])
        if prev_dt is not None and report_dt is not None and report_dt < prev_dt:
            is_newer_or_equal = False

        if is_newer_or_equal:
            prev_cnt = int(prev_machine["last_session_count"])
            prev_tok = int(prev_machine["last_total_tokens"])
            cur_cnt = int(payload.local_summary.session_count)
            cur_tok = int(payload.local_summary.total_tokens)
            if (prev_tok > 0 and cur_tok < prev_tok) or (prev_cnt > 0 and cur_cnt < prev_cnt):
                rollbacks_detected += 1
                dedupe = f"rollback:{car_id}:{member_id}:{machine_id}:{cur_cnt}:{cur_tok}"
                summary = (
                    f"成员 {member_ctx['name']}（设备 {hostname or machine_id}）本地统计回退："
                    f"会话 {prev_cnt}->{cur_cnt}，总 tokens {prev_tok:,}->{cur_tok:,}（疑似删除本地会话库）"
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO anomalies (
                        car_id, member_id, dedupe_key, kind, severity, ts,
                        group_name, summary, details_json, status, created_at
                    ) VALUES (?, ?, ?, 'rollback', 'high', ?, 'local_db', ?, ?, 'open', ?)
                    """,
                    (
                        car_id,
                        member_id,
                        dedupe,
                        report_ts,
                        summary,
                        json.dumps(
                            {
                                "machine_id": machine_id,
                                "hostname": hostname,
                                "prev_session_count": prev_cnt,
                                "cur_session_count": cur_cnt,
                                "prev_total_tokens": prev_tok,
                                "cur_total_tokens": cur_tok,
                            },
                            ensure_ascii=False,
                        ),
                        now_iso,
                    ),
                )

    if is_newer_or_equal:
        conn.execute(
            """
            INSERT INTO member_machines (member_id, machine_id, hostname, last_seen, last_session_count, last_total_tokens)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(member_id, machine_id) DO UPDATE SET
                hostname = excluded.hostname,
                last_seen = excluded.last_seen,
                last_session_count = excluded.last_session_count,
                last_total_tokens = excluded.last_total_tokens
            """,
            (
                member_id,
                machine_id,
                hostname,
                report_ts,
                int(payload.local_summary.session_count),
                int(payload.local_summary.total_tokens),
            ),
        )

    # 2a. Sampler capability (drives which ONE machine samples the family pool). Live reports only.
    if not payload.replayed:
        conn.execute(
            "UPDATE members SET quota_capable_at = ?, quota_error = ? WHERE id = ?",
            (now_iso if payload.quota_capable else None, (payload.quota_error or "")[:200], member_id),
        )

    # 2. Update member heartbeat metadata (never move last_seen backwards on replay)
    conn.execute(
        """
        UPDATE members
        SET last_seen = CASE WHEN last_seen IS NULL OR ? > last_seen OR last_seen > ? THEN ? ELSE last_seen END,
            last_machine = CASE WHEN ? != '' THEN ? ELSE last_machine END,
            last_account_email = CASE WHEN ? != '' THEN ? ELSE last_account_email END
        WHERE id = ?
        """,
        (report_ts, now_iso, report_ts, hostname, hostname, account_email, account_email, member_id),
    )

    conn.execute(
        """
        INSERT OR IGNORE INTO heartbeats (
            car_id, member_id, machine_id, ts, hostname,
            local_session_count, local_total_tokens, has_quota, report_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            car_id,
            member_id,
            machine_id,
            report_ts,
            hostname,
            int(payload.local_summary.session_count),
            int(payload.local_summary.total_tokens),
            1 if payload.quota is not None else 0,
            report_id,
        ),
    )

    # 3. Idempotent session + session_daily_usage + usage_buckets ingestion
    sessions_ingested = 0
    for s in payload.sessions:
        source = (s.source or "cli").strip()
        prev_sess = conn.execute(
            """
            SELECT prompt_tokens, output_tokens, cached_tokens, thought_tokens, step_count
            FROM sessions
            WHERE member_id = ? AND source = ? AND session_id = ?
            """,
            (member_id, source, s.session_id),
        ).fetchone()

        new_total = s.prompt_tokens + s.output_tokens + s.cached_tokens + s.thought_tokens
        prev_total = 0
        if prev_sess is not None:
            prev_total = (
                int(prev_sess["prompt_tokens"])
                + int(prev_sess["output_tokens"])
                + int(prev_sess["cached_tokens"])
                + int(prev_sess["thought_tokens"])
            )
            if new_total < prev_total:
                rollbacks_detected += 1
                dedupe = f"sess_rb:{car_id}:{member_id}:{source}:{s.session_id}:{new_total}"
                conn.execute(
                    """
                    INSERT OR IGNORE INTO anomalies (
                        car_id, member_id, dedupe_key, kind, severity, ts,
                        group_name, summary, details_json, status, created_at
                    ) VALUES (?, ?, ?, 'session_rollback', 'high', ?, 'local_db', ?, ?, 'open', ?)
                    """,
                    (
                        car_id,
                        member_id,
                        dedupe,
                        report_ts,
                        f"成员 {member_ctx['name']} 会话 {s.session_id[:12]} 用量回退 ({prev_total:,}->{new_total:,})",
                        json.dumps(
                            {
                                "session_id": s.session_id,
                                "source": source,
                                "prev_total": prev_total,
                                "new_total": new_total,
                            },
                            ensure_ascii=False,
                        ),
                        now_iso,
                    ),
                )

        models_dump = {k: v.model_dump() for k, v in s.models.items()}
        conn.execute(
            """
            INSERT INTO sessions (
                member_id, source, session_id, machine_id, models_json,
                prompt_tokens, output_tokens, cached_tokens, thought_tokens,
                step_count, first_ts, last_ts, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(member_id, source, session_id) DO UPDATE SET
                machine_id = excluded.machine_id,
                models_json = excluded.models_json,
                prompt_tokens = excluded.prompt_tokens,
                output_tokens = excluded.output_tokens,
                cached_tokens = excluded.cached_tokens,
                thought_tokens = excluded.thought_tokens,
                step_count = excluded.step_count,
                first_ts = COALESCE(excluded.first_ts, sessions.first_ts),
                last_ts = COALESCE(excluded.last_ts, sessions.last_ts),
                updated_at = excluded.updated_at
            """,
            (
                member_id,
                source,
                s.session_id,
                machine_id,
                json.dumps(models_dump, ensure_ascii=False),
                s.prompt_tokens,
                s.output_tokens,
                s.cached_tokens,
                s.thought_tokens,
                s.step_count,
                s.first_ts,
                s.last_ts,
                now_iso,
            ),
        )

        # Replace ONLY this session's daily rows (never clobbers other sessions on the same day!)
        if s.daily:
            conn.execute(
                "DELETE FROM session_daily_usage WHERE member_id = ? AND source = ? AND session_id = ?",
                (member_id, source, s.session_id),
            )
            conn.executemany(
                """
                INSERT INTO session_daily_usage (
                    member_id, source, session_id, date, model,
                    prompt_tokens, output_tokens, cached_tokens, thought_tokens, steps, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(member_id, source, session_id, date, model) DO UPDATE SET
                    prompt_tokens = excluded.prompt_tokens,
                    output_tokens = excluded.output_tokens,
                    cached_tokens = excluded.cached_tokens,
                    thought_tokens = excluded.thought_tokens,
                    steps = excluded.steps,
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        member_id,
                        source,
                        s.session_id,
                        d.date,
                        d.model,
                        d.prompt,
                        d.output,
                        d.cached,
                        d.thought,
                        d.steps,
                        now_iso,
                    )
                    for d in s.daily
                ],
            )

        # Replace ONLY this session's 5-min time buckets (or synthesize delta bucket for simple clients)
        if s.time_buckets:
            _replace_session_buckets(conn, member_id, source, s.session_id, s.time_buckets, now_iso)
        elif new_total > prev_total and report_dt is not None:
            # Fallback synthesis for clients without granular step time_buckets
            dp = max(0, s.prompt_tokens - (int(prev_sess["prompt_tokens"]) if prev_sess else 0))
            do = max(0, s.output_tokens - (int(prev_sess["output_tokens"]) if prev_sess else 0))
            dc = max(0, s.cached_tokens - (int(prev_sess["cached_tokens"]) if prev_sess else 0))
            dth = max(0, s.thought_tokens - (int(prev_sess["thought_tokens"]) if prev_sess else 0))
            dst = max(0, s.step_count - (int(prev_sess["step_count"]) if prev_sess else 0))
            dominant_model = max(
                s.models.items(),
                key=lambda kv: kv[1].prompt + kv[1].output + kv[1].cached + kv[1].thought,
                default=("unknown", None),
            )[0]
            pool_grp = classify_model_pool(dominant_model)
            b_ts = floor_5min_iso(parse_iso_ts(s.last_ts) or report_dt)
            conn.execute(
                """
                INSERT INTO usage_buckets (
                    member_id, source, session_id, bucket_ts, pool_group,
                    prompt_tokens, output_tokens, cached_tokens, thought_tokens, steps, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(member_id, source, session_id, bucket_ts, pool_group) DO UPDATE SET
                    prompt_tokens = usage_buckets.prompt_tokens + excluded.prompt_tokens,
                    output_tokens = usage_buckets.output_tokens + excluded.output_tokens,
                    cached_tokens = usage_buckets.cached_tokens + excluded.cached_tokens,
                    thought_tokens = usage_buckets.thought_tokens + excluded.thought_tokens,
                    steps = usage_buckets.steps + excluded.steps,
                    updated_at = excluded.updated_at
                """,
                (member_id, source, s.session_id, b_ts, pool_grp, dp, do, dc, dth, dst, now_iso),
            )
            if dominant_model and dominant_model != "unknown":
                conn.execute(
                    """
                    INSERT INTO model_buckets (
                        member_id, source, session_id, bucket_ts, model, pool_group,
                        prompt_tokens, output_tokens, cached_tokens, thought_tokens, steps, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(member_id, source, session_id, bucket_ts, model) DO UPDATE SET
                        prompt_tokens = model_buckets.prompt_tokens + excluded.prompt_tokens,
                        output_tokens = model_buckets.output_tokens + excluded.output_tokens,
                        cached_tokens = model_buckets.cached_tokens + excluded.cached_tokens,
                        thought_tokens = model_buckets.thought_tokens + excluded.thought_tokens,
                        steps = model_buckets.steps + excluded.steps,
                        updated_at = excluded.updated_at
                    """,
                    (member_id, source, s.session_id, b_ts, dominant_model, pool_grp, dp, do, dc, dth, dst, now_iso),
                )

        sessions_ingested += 1

    # 4. Record quota snapshots if present (idempotent on report_id)
    quota_rows = 0
    if payload.quota is not None:
        sampled_dt = parse_iso_ts(payload.quota.sampled_at)
        if sampled_dt and now_dt and sampled_dt > now_dt:
            sampled_dt = now_dt
        snap_ts = sampled_dt.isoformat().replace("+00:00", "Z") if sampled_dt else report_ts
        raw_quota_json = json.dumps(payload.quota.model_dump(), ensure_ascii=False)
        prompt_credits = payload.quota.credits.prompt_available if payload.quota.credits else None
        flow_credits = payload.quota.credits.flow_available if payload.quota.credits else None
        for grp in payload.quota.groups:
            cg = canonicalize_quota_group(grp.name)
            for b in grp.buckets:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO quota_snapshots (
                        car_id, member_id, account_email, ts, group_name, canonical_group,
                        window_name, remaining_fraction, reset_time, disabled,
                        prompt_credits, flow_credits, raw_json, report_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        car_id,
                        member_id,
                        account_email,
                        snap_ts,
                        grp.name,
                        cg,
                        b.window,
                        float(b.remaining_fraction),
                        b.reset_time,
                        1 if b.disabled else 0,
                        prompt_credits,
                        flow_credits,
                        raw_quota_json,
                        report_id,
                    ),
                )
                quota_rows += cur.rowcount
        if quota_rows > 0:
            conn.execute("UPDATE cars SET last_quota_received_at = ? WHERE id = ?", (now_iso, car_id))

    # 5. Trigger lightweight reconciliation when a quota snapshot arrived
    flagged_new = 0
    if run_reconcile and quota_rows > 0:
        car_row = conn.execute("SELECT * FROM cars WHERE id = ?", (car_id,)).fetchone()
        if car_row:
            rec = reconcile_car(conn, dict(car_row), hours=6, persist=True)
            flagged_new = rec["flagged_count"]

    return {
        "ok": True,
        "server_time": now_iso,
        "car_id": car_id,
        "member_id": member_id,
        "sessions_ingested": sessions_ingested,
        "quota_rows": quota_rows,
        "rollbacks_detected": rollbacks_detected,
        "flagged_windows": flagged_new,
        "heartbeat_interval_sec": int(member_ctx["car_heartbeat_interval_sec"]),
        **(quota_sampling_directive(conn, car_id, member_id) if run_reconcile else {}),
    }


def ingest_batch(
    conn: sqlite3.Connection,
    member_ctx: dict[str, Any],
    items: list[ReportPayload],
) -> dict[str, Any]:
    """Chronologically ingest offline-queued reports in a single transaction."""
    sorted_items = sorted(items, key=lambda it: it.reported_at or "")
    total_sessions = 0
    total_quota = 0
    total_rollbacks = 0
    for it in sorted_items:
        res = ingest_report(conn, member_ctx, it, run_reconcile=False)
        total_sessions += res["sessions_ingested"]
        total_quota += res["quota_rows"]
        total_rollbacks += res["rollbacks_detected"]

    flagged_new = 0
    if total_quota > 0:
        car_row = conn.execute("SELECT * FROM cars WHERE id = ?", (int(member_ctx["car_id"]),)).fetchone()
        if car_row:
            rec = reconcile_car(conn, dict(car_row), hours=24, persist=True)
            flagged_new = rec["flagged_count"]

    return {
        "ok": True,
        "server_time": utc_now_iso(),
        "car_id": int(member_ctx["car_id"]),
        "member_id": int(member_ctx["id"]),
        "items_ingested": len(sorted_items),
        "sessions_ingested": total_sessions,
        "quota_rows": total_quota,
        "rollbacks_detected": total_rollbacks,
        "flagged_windows": flagged_new,
        "heartbeat_interval_sec": int(member_ctx["car_heartbeat_interval_sec"]),
        **quota_sampling_directive(conn, int(member_ctx["car_id"]), int(member_ctx["id"])),
    }


def _replace_session_buckets(
    conn: sqlite3.Connection, member_id: int, source: str, session_id: str, items: list, now_iso: str
) -> None:
    """Replace this session's 5-min buckets: pool totals in usage_buckets, per-model split in model_buckets."""
    pools: dict[tuple[str, str], list[int]] = {}
    models: dict[tuple[str, str], tuple[str, list[int]]] = {}
    for tb in items:
        vals = [tb.prompt, tb.output, tb.cached, tb.thought, tb.steps]
        acc = pools.setdefault((tb.bucket_ts, tb.pool_group), [0, 0, 0, 0, 0])
        for i, v in enumerate(vals):
            acc[i] += v
        model = (tb.model or "").strip()
        if model:
            _, macc = models.setdefault((tb.bucket_ts, model), (tb.pool_group, [0, 0, 0, 0, 0]))
            for i, v in enumerate(vals):
                macc[i] += v
    conn.execute(
        "DELETE FROM usage_buckets WHERE member_id = ? AND source = ? AND session_id = ?",
        (member_id, source, session_id),
    )
    conn.execute(
        "DELETE FROM model_buckets WHERE member_id = ? AND source = ? AND session_id = ?",
        (member_id, source, session_id),
    )
    conn.executemany(
        """
        INSERT INTO usage_buckets (
            member_id, source, session_id, bucket_ts, pool_group,
            prompt_tokens, output_tokens, cached_tokens, thought_tokens, steps, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [(member_id, source, session_id, ts, pool, *v, now_iso) for (ts, pool), v in pools.items()],
    )
    if models:
        conn.executemany(
            """
            INSERT INTO model_buckets (
                member_id, source, session_id, bucket_ts, model, pool_group,
                prompt_tokens, output_tokens, cached_tokens, thought_tokens, steps, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [(member_id, source, session_id, ts, model, pool, *v, now_iso) for (ts, model), (pool, v) in models.items()],
        )

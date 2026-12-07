from __future__ import annotations

import json
from typing import Any, Literal
from pydantic import BaseModel, Field, ConfigDict


class ModelUsagePayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    prompt: int = Field(default=0, ge=0)
    output: int = Field(default=0, ge=0)
    cached: int = Field(default=0, ge=0)
    thought: int = Field(default=0, ge=0)
    steps: int = Field(default=0, ge=0)


class DailyUsageItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    date: str = Field(min_length=8, max_length=16)
    model: str = Field(min_length=1, max_length=128)
    prompt: int = Field(default=0, ge=0)
    output: int = Field(default=0, ge=0)
    cached: int = Field(default=0, ge=0)
    thought: int = Field(default=0, ge=0)
    steps: int = Field(default=0, ge=0)


class TimeBucketItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    bucket_ts: str = Field(min_length=10, max_length=40)
    pool_group: str = Field(min_length=1, max_length=64)
    # Model name (thinking-level suffix allowed). Empty from clients older than per-model calibration.
    model: str = Field(default="", max_length=128)
    prompt: int = Field(default=0, ge=0)
    output: int = Field(default=0, ge=0)
    cached: int = Field(default=0, ge=0)
    thought: int = Field(default=0, ge=0)
    steps: int = Field(default=0, ge=0)


class SessionPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    session_id: str = Field(min_length=1, max_length=128)
    source: str = Field(default="cli", max_length=32)
    models: dict[str, ModelUsagePayload] = Field(default_factory=dict)
    daily: list[DailyUsageItem] = Field(default_factory=list)
    time_buckets: list[TimeBucketItem] = Field(default_factory=list)
    prompt_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cached_tokens: int = Field(default=0, ge=0)
    thought_tokens: int = Field(default=0, ge=0)
    step_count: int = Field(default=0, ge=0)
    first_ts: str | None = Field(default=None, max_length=40)
    last_ts: str | None = Field(default=None, max_length=40)


class QuotaCredits(BaseModel):
    model_config = ConfigDict(extra="ignore")

    prompt_available: float | None = None
    flow_available: float | None = None


class QuotaBucket(BaseModel):
    model_config = ConfigDict(extra="ignore")

    window: str = Field(default="5h", max_length=32)
    remaining_fraction: float = Field(ge=0.0, le=1.0)
    reset_time: str = Field(default="", max_length=64)
    disabled: bool = False


class QuotaGroup(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = Field(min_length=1, max_length=128)
    buckets: list[QuotaBucket] = Field(default_factory=list)


class QuotaPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    account_email: str = Field(default="", max_length=160)
    tier: str = Field(default="", max_length=64)
    credits: QuotaCredits | None = None
    groups: list[QuotaGroup] = Field(default_factory=list)
    # "agy_cli_usage" for the official `agy -p /usage` sampler. Free-form, never rejected.
    source: str = ""
    # When the client actually ran the sampler (UTC ISO). Snapshot ts uses this when present.
    sampled_at: str | None = None


class LocalSummaryPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    session_count: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)


class ReportPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    report_id: str | None = Field(default=None, max_length=128)
    member_name: str = Field(default="", max_length=64)
    machine: str = Field(default="", max_length=128)
    machine_id: str = Field(default="", max_length=128)
    reported_at: str | None = Field(default=None, max_length=40)
    heartbeat: bool = True
    replayed: bool = False
    sessions: list[SessionPayload] = Field(default_factory=list, max_length=200)
    quota: QuotaPayload | None = None
    # Client can run `agy /usage` on this machine (agy binary found). Used to pick the pool's sampler.
    quota_capable: bool = False
    # Last sampling error on the client ("" if none). Truncated server-side, never rejected.
    quota_error: str = ""
    local_summary: LocalSummaryPayload = Field(default_factory=LocalSummaryPayload)


class BatchReportPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    items: list[ReportPayload] = Field(default_factory=list, max_length=200)


class LoginRequest(BaseModel):
    admin_key: str = Field(min_length=1, max_length=256)


class CarCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    tier: Literal["5x", "20x"] = "5x"
    car_type: Literal["shared", "duo", "friends", "web"] = "shared"
    max_seats: int = Field(default=6, ge=1, le=12)
    heartbeat_interval_sec: int = Field(default=300, ge=30, le=3600)
    offline_multiplier: float = Field(default=2.5, ge=1.5, le=10.0)
    alert_tolerance: float = Field(default=0.05, ge=0.01, le=0.5)
    share_mode: Literal["equal", "weighted"] = "equal"
    pool_mode_overrides: dict[str, Literal["auto", "shared", "per_member"]] = Field(default_factory=dict)
    notes: str = Field(default="", max_length=500)


class CarUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    tier: Literal["5x", "20x"] | None = None
    car_type: Literal["shared", "duo", "friends", "web"] | None = None
    max_seats: int | None = Field(default=None, ge=1, le=12)
    heartbeat_interval_sec: int | None = Field(default=None, ge=30, le=3600)
    offline_multiplier: float | None = Field(default=None, ge=1.5, le=10.0)
    alert_tolerance: float | None = Field(default=None, ge=0.01, le=0.5)
    share_mode: Literal["equal", "weighted"] | None = None
    pool_mode_overrides: dict[str, Literal["auto", "shared", "per_member"]] | None = None
    notes: str | None = Field(default=None, max_length=500)
    status: Literal["active", "archived"] | None = None


class MemberCreateRequest(BaseModel):
    car_id: int
    name: str = Field(min_length=1, max_length=64)
    role: Literal["owner", "member"] = "member"
    share_weight: float = Field(default=1.0, gt=0.0, le=100.0)


class MemberUpdateRequest(BaseModel):
    car_id: int | None = None
    name: str | None = Field(default=None, min_length=1, max_length=64)
    role: Literal["owner", "member"] | None = None
    share_weight: float | None = Field(default=None, gt=0.0, le=100.0)
    active: bool | None = None


class AnomalyActionRequest(BaseModel):
    status: Literal["open", "resolved", "ignored"]


class MemberTransferRequest(BaseModel):
    action: Literal["transfer", "to_public", "claim_public"]
    to_member_id: int | None = None
    amount_pct: float = Field(gt=0.0, le=100.0)
    note: str = Field(default="", max_length=120)


class AdminTransferRequest(BaseModel):
    action: Literal["transfer", "to_public", "claim_public"]
    from_member_id: int | None = None
    to_member_id: int | None = None
    amount_pct: float = Field(gt=0.0, le=100.0)
    note: str = Field(default="", max_length=120)
    period: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}$")


def safe_json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default

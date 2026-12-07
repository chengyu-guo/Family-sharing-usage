"""Per-model relative token prices: the STARTING POINT for quota calibration, not the answer.

Antigravity documents that quota "is consumed proportionally to the cost of the tokens". List prices give
the ratios between models, and between new input / cache reads / output, inside one pool. reconcile then
measures each model's real cost from `agy /usage` pool drops (fit_model_factors) and corrects these ratios,
so a stale or missing entry only costs accuracy until enough usage of that model has been observed.

Mirrored in client-go/internal/scanner/pricing.go (local display only). Keep the two tables in sync.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass(frozen=True)
class Price:
    """USD per 1M tokens. Thinking tokens bill as output."""

    input: float
    cache_read: float
    output: float


# (pattern, effective-from UTC date, price). The pattern is matched against the normalised model family
# (lower case, '-'/'_' -> space). Longest matching pattern wins; among its entries the latest one whose
# date is <= the usage time applies, so a price change keeps old usage at the old price.
# Sources (2026-12, third-party trackers + Anthropic's pricing page): see README "额度校准".
PRICE_TABLE: list[tuple[str, str, Price]] = [
    ("opus", "2026-01-01", Price(4.00, 0.20, 20.00)),
    ("sonnet", "2026-01-01", Price(2.00, 0.10, 10.00)),
    ("haiku", "2026-01-01", Price(1.00, 0.10, 5.00)),
    ("gpt", "2026-01-01", Price(1.25, 0.125, 10.00)),
    ("neon", "2026-01-01", Price(3.00, 0.15, 15.00)),
    ("carbon", "2026-01-01", Price(2.00, 0.10, 10.00)),
    ("carbon", "2026-12-01", Price(4.00, 0.20, 20.00)),
    ("hydrogen", "2026-01-01", Price(1.50, 0.075, 7.50)),
    ("flash", "2026-01-01", Price(0.30, 0.03, 2.50)),
    ("gemini 3.1 pro", "2026-01-01", Price(2.00, 0.20, 12.00)),
]

# One "effective token" = one new input token of the pool's reference model (Neon / Sonnet), so the
# numbers stay comparable to raw input tokens. Also the price used when no pattern matches.
POOL_REFERENCE: dict[str, Price] = {
    "gemini": Price(3.00, 0.15, 15.00),
    "claude_gpt": Price(2.00, 0.10, 10.00),
    "other": Price(1.00, 0.10, 5.00),
}

# Label for usage reported by old clients that send pool totals without a model.
UNSPLIT_MODEL = ""

_LEVEL_SUFFIX = re.compile(r"\s*\((?:minimal|low|medium|high|xhigh|max)\)\s*$", re.IGNORECASE)


def model_family(model: str) -> str:
    """'Gemini 4 Neon (High)' -> 'Gemini 4 Neon'. Thinking level changes token counts, not price."""
    return _LEVEL_SUFFIX.sub("", (model or "").strip())


def _norm(model: str) -> str:
    return re.sub(r"[-_]+", " ", model_family(model).lower())


def _parse_day(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)


_TABLE = sorted(((p, _parse_day(d), price) for p, d, price in PRICE_TABLE), key=lambda x: (-len(x[0]), x[1]))


def price_for(model: str, pool: str, at: datetime | None = None) -> tuple[Price, bool]:
    """(price, known). Unknown models get the pool's reference price."""
    m = _norm(model)
    if m:
        best = ""
        chosen: Price | None = None
        first: Price | None = None
        for pattern, since, price in _TABLE:
            if best and len(pattern) < len(best):
                break
            if pattern not in m:
                continue
            best = pattern
            first = first or price
            if at is None or since <= at:
                chosen = price
        if best:
            return (chosen or first), True  # usage older than the first entry: use the earliest price
    return POOL_REFERENCE.get(pool, POOL_REFERENCE["other"]), False


def effective_tokens(
    model: str, pool: str, prompt: int, output: int, cached: int, thought: int, at: datetime | None = None
) -> float:
    """Cost-weighted tokens at list price, in units of the pool reference model's new-input token."""
    price, _ = price_for(model, pool, at)
    ref = POOL_REFERENCE.get(pool, POOL_REFERENCE["other"])
    cost = float(prompt) * price.input + float(cached) * price.cache_read + float(output + thought) * price.output
    return cost / ref.input

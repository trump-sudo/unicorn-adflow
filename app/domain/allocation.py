"""Budget reallocation towards placements that produce *qualified* leads, with guardrails.

Model: qualified leads ~ Poisson(lambda x spend), lambda ~ Gamma prior centred on the pooled
rate of the whole plan (so a placement with little data isn't judged on luck).

Update rule (multiplicative weights): each placement's remaining budget is scaled by its
*conservative* efficiency = 25th percentile of its posterior qualified-leads-per-EUR divided by
the plan average. Using a low quantile means we only move money on evidence, not on a lucky
week. Guardrails: at most +/-20% per rebalance (bigger jumps reset the platforms' delivery
learning), a floor that keeps exploring, and no increase for a placement that is already
underdelivering (it can't absorb more money). The total stays the same. P(best) from Thompson
sampling is reported to explain the decision.

Creatives: qualification rate ~ Beta; a creative that is very likely worse than the best one
in its placement is flagged to pause, a likely winner to boost.
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from decimal import Decimal

from .forecast import money

PRIOR_SPEND = 300.0          # prior strength: as if we had seen EUR 300 of spend at the pooled rate
MAX_STEP = 0.20              # max relative change of a placement's remaining budget per rebalance
FLOOR_SHARE = 0.5            # never cut below 50% of the even share (exploration floor)
MIN_QUALIFIED_TO_ACT = 20    # plan-wide qualified leads before we recommend anything
DRAWS = 4000


@dataclass(frozen=True)
class PlacementStats:
    placement_id: str
    name: str
    channel: str
    spend: Decimal            # spend in the evaluation window
    qualified: int            # qualified leads in the window
    remaining_budget: Decimal
    remaining_days: int
    can_absorb: bool = True   # False when the placement already underdelivers its budget


@dataclass(frozen=True)
class AllocationRow:
    placement_id: str
    name: str
    channel: str
    spend: Decimal
    qualified: int
    cost_per_qualified: Decimal | None
    p_best: float
    efficiency: float
    current_remaining: Decimal
    recommended_remaining: Decimal
    change_pct: float
    current_daily: Decimal
    recommended_daily: Decimal
    reason: str


@dataclass(frozen=True)
class AllocationPlan:
    actionable: bool
    note: str
    rows: list[AllocationRow]


def _gamma_draws(alpha: float, beta: float, rng: random.Random, n: int) -> list[float]:
    return [rng.gammavariate(alpha, 1.0 / beta) for _ in range(n)]


def posterior(stats: list[PlacementStats], seed: str = "adflow") -> tuple[list[float], list[float], float]:
    """-> (P(best) per placement, conservative 25th-percentile rate per placement, pooled rate)."""
    total_spend = sum(float(s.spend) for s in stats)
    total_q = sum(s.qualified for s in stats)
    pooled = (total_q / total_spend) if total_spend > 0 else 0.01
    rng = random.Random(seed)
    draws = []
    for s in stats:
        alpha = max(pooled * PRIOR_SPEND, 0.5) + s.qualified
        beta = PRIOR_SPEND + float(s.spend)
        draws.append(_gamma_draws(alpha, beta, rng, DRAWS))
    wins = [0] * len(stats)
    for i in range(DRAWS):
        best = max(range(len(stats)), key=lambda k: draws[k][i])
        wins[best] += 1
    q25 = [sorted(d)[DRAWS // 4] for d in draws]
    return [w / DRAWS for w in wins], q25, pooled


def p_best(stats: list[PlacementStats], seed: str = "adflow") -> list[float]:
    return posterior(stats, seed)[0]


def _move_budget(current: list[float], rel_eff: list[float], can_absorb: list[bool], floor: float) -> list[float]:
    """Move money from the least efficient placements to the most efficient ones (greedy, worst
    first / best first), within the step caps and only as much as the winners can absorb.
    Only below-average placements give, only above-average ones receive; the total is preserved."""
    give = [min(c * MAX_STEP, max(c - floor, 0.0)) if e < 1 else 0.0 for c, e in zip(current, rel_eff)]
    take = [c * MAX_STEP if e > 1 and ok else 0.0 for c, e, ok in zip(current, rel_eff, can_absorb)]
    move = min(sum(give), sum(take))
    new = list(current)
    left = move
    for i in sorted(range(len(current)), key=lambda k: rel_eff[k]):          # worst first
        d = min(give[i], left)
        new[i] -= d
        left -= d
    left = move
    for i in sorted(range(len(current)), key=lambda k: -rel_eff[k]):         # best first
        u = min(take[i], left)
        new[i] += u
        left -= u
    return new


def recommend(stats: list[PlacementStats], seed: str = "adflow") -> AllocationPlan:
    stats = [s for s in stats if s.remaining_days > 0 and s.remaining_budget > 0]
    if len(stats) < 2:
        return AllocationPlan(False, "need at least two live placements", [])
    probs, q25, pooled = posterior(stats, seed)
    total_q = sum(s.qualified for s in stats)
    current = [float(s.remaining_budget) for s in stats]
    total = sum(current)
    even = total / len(stats)
    actionable = total_q >= MIN_QUALIFIED_TO_ACT
    raw = [q / pooled if pooled > 0 else 1.0 for q in q25]
    avg = sum(c * r for c, r in zip(current, raw)) / total if total else 1.0
    efficiency = [r / avg if avg > 0 else 1.0 for r in raw]  # 1.0 = budget-weighted plan average

    if actionable:
        new = _move_budget(current, efficiency, [s.can_absorb for s in stats], even * FLOOR_SHARE)
        note = f"{total_q} qualified leads in the window; moving up to {int(MAX_STEP * 100)}% per placement"
    else:
        new = current
        note = f"learning: {total_q}/{MIN_QUALIFIED_TO_ACT} qualified leads needed before reallocating"

    rows = []
    for s, p, c, n, e in zip(stats, probs, current, new, efficiency):
        change = (n - c) / c * 100 if c else 0.0
        cpq = money(s.spend / s.qualified) if s.qualified else None
        if not actionable:
            reason = "collecting data"
        elif change > 1:
            reason = f"qualified leads {e:.1f}x as efficient as the plan average (conservative)"
        elif change < -1:
            reason = f"qualified leads cost {1 / e:.1f}x the plan average" if e > 0 else "no qualified leads"
        elif not s.can_absorb and e > 1:
            reason = "efficient but underdelivering: more budget wouldn't be spent"
        elif e < 1:
            reason = "below average; not cut this round (winners can't absorb more)"
        else:
            reason = "keep"
        rows.append(AllocationRow(
            placement_id=s.placement_id,
            name=s.name,
            channel=s.channel,
            spend=money(s.spend),
            qualified=s.qualified,
            cost_per_qualified=cpq,
            p_best=round(p, 3),
            efficiency=round(e, 2),
            current_remaining=money(c),
            recommended_remaining=money(n),
            change_pct=round(change, 1),
            current_daily=money(c / s.remaining_days),
            recommended_daily=money(n / s.remaining_days),
            reason=reason,
        ))
    # Keep the sum exact after cent rounding: put the cents on the largest row.
    if actionable and rows:
        diff = money(total) - sum((r.recommended_remaining for r in rows), Decimal("0"))
        if diff:
            i = max(range(len(rows)), key=lambda k: rows[k].recommended_remaining)
            r = rows[i]
            rows[i] = AllocationRow(**{**r.__dict__, "recommended_remaining": r.recommended_remaining + diff})
    return AllocationPlan(actionable, note, rows)


@dataclass(frozen=True)
class CreativeAdvice:
    creative_id: str
    passed: int
    qualified: int
    qualification_rate: float | None
    p_best_in_placement: float
    advice: str   # boost | pause | keep | learning


def creative_advice(creatives: list[tuple[str, int, int]], seed: str = "creatives") -> list[CreativeAdvice]:
    """creatives: (creative_id, passed_screening, qualified) of one placement."""
    rng = random.Random(seed)
    # only creatives with enough data compete; brand-new ones are "learning"
    mature = [k for k, (_, p, _) in enumerate(creatives) if p >= 15] or list(range(len(creatives)))
    draws = {k: [rng.betavariate(1 + creatives[k][2], 1 + max(creatives[k][1] - creatives[k][2], 0)) for _ in range(DRAWS)]
             for k in mature}
    wins = [0] * len(creatives)
    for i in range(DRAWS):
        wins[max(mature, key=lambda k: draws[k][i])] += 1
    rates = [q / p if p else 0.0 for _, p, q in creatives]
    best_rate = max((rates[k] for k in mature), default=0.0)
    competing = len(mature)
    out = []
    for (cid, passed, q), w, rate in zip(creatives, wins, rates):
        pb = w / DRAWS
        if passed < 15:
            advice = "learning"
        elif competing > 1 and pb >= 0.8:
            advice = "boost"
        elif competing > 1 and pb <= 0.05 and rate < 0.6 * best_rate:
            advice = "pause"
        elif competing > 1 and pb <= 0.05:
            advice = "reduce"
        else:
            advice = "keep"
        out.append(CreativeAdvice(cid, passed, q, round(q / passed * 100, 1) if passed else None, round(pb, 3), advice))
    return out

"""Use-case flows with in-memory adapters and the in-process platform sandbox."""
from datetime import timedelta
from decimal import Decimal

from app.domain.leads import CrmStatus, Lead, LeadStatusChange
from app.domain.models import Channel, IncidentStatus


async def test_backfill_then_repull_is_idempotent(world):
    facts_before = len(world.spend._facts)
    leads_before = len(world.leads._leads)
    assert facts_before > 15000 and leads_before > 3000
    world.cursors._values.clear()          # force a full re-read (e.g. lost cursors)
    await world.sync.pull()
    assert len(world.spend._facts) == facts_before
    assert len(world.leads._leads) == leads_before


async def test_breaker_pauses_campaign_on_bot_attack_and_resolve_resumes(world):
    world.sandbox.start_attack("meta-prosp-03", 8, 60)
    for _ in range(4):
        world.clock.advance(minutes=5)
        await world.sync.pull()
    incidents = await world.incidents.list()
    assert len(incidents) == 1
    inc = incidents[0]
    assert inc.external_id == "meta-prosp-03" and inc.platform_paused
    assert inc.observed_multiple >= 5 and inc.estimated_savings > 0
    assert world.sandbox.is_paused("meta-prosp-03")
    # no second incident while the first one is open
    world.clock.advance(minutes=5)
    await world.sync.pull()
    assert len(await world.incidents.list()) == 1

    resolved = await world.incident_service.resolve(inc.id, "checked with client")
    assert resolved.status is IncidentStatus.RESOLVED and not world.sandbox.is_paused("meta-prosp-03")


async def test_normal_delivery_never_trips(world):
    for _ in range(24):
        world.clock.advance(minutes=30)
        await world.sync.pull()
    assert await world.incidents.list() == []


async def test_pacing_report(world):
    r = await world.analytics.pacing(world.plan.id)
    statuses = {p["external_id"]: p["status"].value if hasattr(p["status"], "value") else p["status"] for p in r["placements"]}
    assert statuses["meta-retarg-04"] == "under"         # delivers at 0.7x
    assert statuses["tiktok-spark-05"] in ("over", "overspent")
    spark = next(p for p in r["placements"] if p["external_id"] == "tiktok-spark-05")
    assert spark["depletion_at"] is not None and spark["depletion_at"] < world.sandbox.flight_end
    assert r["total_spend"] > 0 and r["placements"][0]["days_learned"] >= 10


async def test_reconciliation_uses_latest_versions(world):
    world.clock.advance(days=3)
    await world.sync.pull()
    rec = await world.analytics.reconciliation(world.plan.id)
    s = rec["summary"]
    assert s["restated_delta"] < 0                       # refunds lower the ledger
    assert abs(s["ledger_total"] - (s["provisional_total"] + s["restated_delta"])) <= Decimal("0.10")  # per-row cent rounding
    assert any(r["status"] == "final" for r in rec["rows"])


async def test_status_before_lead_is_parked_then_applied(world):
    change = LeadStatusChange("late-1", CrmStatus.QUALIFIED, 1, world.clock.now())
    assert await world.ingestion.handle(change) == "parked"
    lead = Lead("late-1", "gads-brand-01", "rsa-winter", Channel.GOOGLE_ADS, world.clock.now() - timedelta(minutes=30),
                "+49 151 9876543", "mia@web.de", "91.2.3.4", 25.0)
    assert await world.ingestion.handle(lead) == "accepted"
    assert (await world.leads.get("late-1")).crm_status is CrmStatus.QUALIFIED


async def test_unknown_or_mismatched_campaigns_are_rejected(world):
    lead = Lead("x-1", "nope", "c", Channel.META, world.clock.now(), "+49 151 1112223", "a@b.de", "1.1.1.1", 20.0)
    assert await world.ingestion.handle(lead) == "unknown_placement"
    wrong = Lead("x-2", "gads-brand-01", "c", Channel.META, world.clock.now(), "+49 151 1112223", "a@b.de", "1.1.1.1", 20.0)
    assert await world.ingestion.handle(wrong) == "channel_mismatch"


async def test_funnel_and_rebalance_shift_budget_to_qualified_leads(world):
    f = await world.analytics.funnel(world.plan.id)
    rows = {r["key"]: r for r in f["placements"]}
    # TikTok Spark gets the cheapest raw leads but expensive qualified ones
    assert Decimal(rows["tiktok-spark-05"]["cost_per_lead"]) < Decimal(rows["gads-brand-01"]["cost_per_lead"])
    assert Decimal(rows["tiktok-spark-05"]["cost_per_qualified"]) > Decimal(rows["gads-brand-01"]["cost_per_qualified"])
    giveaway = next(c for c in f["creatives"]["tiktok-spark-05"] if c["key"] == "tt-giveaway")
    assert giveaway["advice"] == "pause"

    total_before = sum(p.budget for p in (await world.plans.get_plan(world.plan.id)).placements)
    result = await world.rebalance.apply(world.plan.id)
    assert result["applied"]
    plan = await world.plans.get_plan(world.plan.id)
    assert abs(sum(p.budget for p in plan.placements) - total_before) < Decimal("0.05")
    brand = next(p for p in plan.placements if p.external_id == "gads-brand-01")
    assert brand.budget > Decimal("18000") and brand.rebased_at == world.clock.now()
    assert world.sandbox._lifetime_budget["gads-brand-01"] == brand.budget

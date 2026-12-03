# AdFlow: ad spend control for media plans

**Live demo:** https://trump-sudo.github.io/unicorn-adflow/ (the project's real Python code running in your browser via WebAssembly)

![Pacing and forecast](docs/screenshots/pacing.jpg)

AdFlow watches the money of a media plan running on Google Ads, Meta and TikTok and acts on it:

1. **Spend circuit breaker.** A Kafka stream processor compares every 15-minute spend window with the
   seasonal norm. At 5x normal (bots, a broken bid) it pauses the campaign **through the platform API**
   and opens an incident with the money it saved. A human resumes it with one click.
2. **Seasonal pacing and depletion forecast.** Expected spend follows a learned hour-of-week delivery profile
   and calendar peaks (sales days), not a straight line. The forecast gives a date: *runs out on 14 Dec, 20:14
   (range 14–15 Dec)*, with a band from the run-rate spread.
3. **Restatement reconciliation.** Platforms revise a day's spend for ~3 days (invalid-click refunds,
   attribution updates). Daily reports are versioned: a newer version replaces an older one even when they arrive
   out of order. Provisional vs reported spend per day, final after 72 h, late revisions flagged.
4. **Budget by qualified leads, not by leads.** Leads from every placement and creative go through a junk filter
   (bot-speed forms, disposable emails, duplicate phones, IP bursts, invalid numbers). The CRM then reports which
   leads were qualified and which bought. The budget moves to the sources that bring *qualified* leads cheaply,
   with guardrails. Weak creatives are flagged to pause.

Built as a test project for a Python API Developer position (advertising technology).

| ![Circuit breaker](docs/screenshots/circuit-breaker.jpg) | ![Leads and budget](docs/screenshots/leads-budget.jpg) |
|---|---|

## Run it

```bash
docker compose up --build
```

- Dashboard: http://localhost:8000 · API docs: http://localhost:8000/docs
- Platform sandbox API: http://localhost:9000/docs

Simulated time runs 30x faster than real time (`ADFLOW_SIM_SCALE`): one real minute is half a day of
delivery. On first start the plan is created and 11 days of history are pulled through Kafka. On the
**Circuit breaker** tab press **Attack** on any campaign and watch it get paused within a few simulated minutes.

Tests: `docker compose --profile test run --rm tests` (or locally: `pip install -r requirements-dev.txt && pytest -q`).

### Without Docker

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.api.main:app          # one process: SQLite, in-process sandbox, no broker
```

## Architecture

```
 ┌──────────────── platform sandbox (HTTP) ───────────────┐
 │ Google Ads · Meta · TikTok · CRM   (+ shared sim clock)│
 └──────▲───────────────┬─────────────────────────▲───────┘
        │ pause/budget  │ reports, leads           │ pause (breaker)
        │               ▼                          │
   ┌────┴────┐   Celery beat/worker ──► Kafka ──► consumer ──► PostgreSQL
   │   API   │   (incremental pulls,    3 topics   (batch ingest,     ▲
   │ FastAPI │    cursors, Redis lock)             breaker, screening)│
   └────┬────┘─────────────────── reads ─────────────────────────────┘
        └── dashboard
```

| Service | Role |
|---|---|
| `sandbox` | Platform and CRM simulation behind platform-shaped HTTP APIs, the time authority |
| `worker` | Celery beat + worker: incremental pulls (per-channel cursors, overlap window, Redis lock), optional daily autopilot rebalance |
| `consumer` | Kafka stream processor: `getmany` → one ingestion batch → commit (at-least-once + idempotent) |
| `api` | FastAPI: reports, incidents, rebalance, dashboard |
| `kafka` / `postgres` / `redis` | KRaft single node · storage · Celery broker + locks |

**Kafka topics**: `ad-spend-intraday` (key = campaign, ordering for the breaker window),
`ad-spend-daily` (key = campaign), `crm-leads` (key = lead, so a lead and its status changes stay in order).

**Hexagonal layout.** `domain` holds pure rules, `application` holds use cases and ports, and `adapters` holds SQL,
Kafka, the HTTP gateway and in-memory fakes. The static demo runs `domain` + `application` + the sandbox unchanged
in Pyodide, swapping only the adapters.

```
app/
  domain/        forecast, delivery profile, breaker, reconciliation, leads, allocation, models
  application/   use cases (ingestion, sync, incidents, rebalance), analytics, ports
  adapters/      SQLAlchemy repos, Kafka codec/producer, HTTP + in-process gateways, in-memory repos
  sandbox/       platform/CRM simulation, native payload formats, HTTP API
  api/           FastAPI app
  workers/       Celery app, Kafka consumer
  demo/          facade for the in-browser demo
web/             dashboard (vanilla JS, no build step)
scripts/         build_demo.py: static GitHub Pages build with vendored Pyodide
```

## How the logic works

**Seasonal plan.** The delivery profile (24 hourly × 7 weekday weights) is learned from the placement's own
complete days with *medians* (one bot-attack day doesn't bend it) and blended with a prior while history is short.
Calendar multipliers scale whole days. Expected spend by now = budget × (profile weight passed / total weight).
Statuses: under < 90% / over > 110% of plan; overspent overrides everything. The dashboard also shows what a
straight-line plan would say, so you can see the false alarms it raises at night and on quiet days.

**Forecast.** Run rate = actual / planned over the last 3 complete days; σ = spread over 7 days.
Depletion = the moment cumulative spend at that run rate hits the budget, computed for rate ± σ to give a range.
After a budget change the plan is *rebased*: spend so far is kept, and the new remainder is spread over the remaining weight.

**Circuit breaker.** Runs on fresh intraday facts only: a fact more than 30 minutes late is history, not an emergency. Normal
= seasonal planned spend for the window × max(1, run rate). It trips when the window ≥ 5x normal and ≥ €15. Savings
estimate = excess rate × 4 h (time for a human to notice), capped by the remaining budget. One open incident per campaign.

**Restatements.** Every version is stored. The current one is the highest version (out-of-order safe). The ledger
uses the latest report when there is one, else the provisional intraday sum.

**Lead quality and reallocation.**
- Funnel per placement and creative: leads → passed filter → qualified → customers, with cost per lead,
  qualified lead and customer, plus ROAS. Leads younger than 2 h are left out because they haven't been called yet.
- Qualified leads ~ Poisson(λ × spend) with a Gamma prior at the plan's pooled rate.
- Efficiency = the *25th percentile* of λ relative to the plan average. Money only moves from below-average to
  above-average placements, worst-first and best-first, at most ±20% per rebalance (bigger jumps reset platform
  learning). Placements that already underdeliver get no increase because they couldn't spend it. The total stays the same.
- Applying the rebalance writes the new budgets in AdFlow and on the platforms.
- Creatives: Beta posterior on qualification rate. A creative is marked *pause* when it's very unlikely to be the
  best and its rate is under 60% of the best one's.

**Platform sandbox.** Delivery follows the hour-of-week profile, promo days, per-campaign speed and diminishing
returns when a budget is scaled up. Pauses and budget changes affect future delivery. An attack multiplies
spend with bot traffic and floods the funnel with junk. Daily reports get revised (refunds include most of the attack
spend) and occasionally arrive late. Every campaign/creative has a hidden lead quality the system has to discover.
Everything is deterministic per (campaign, day), so a reported period never changes.

## API

| Method | Path | |
|---|---|---|
| `GET` | `/api/plans`, `/api/plans/{id}` | Plans with placements and calendar |
| `POST` | `/api/plans`, `/api/plans/{id}/placements` | Create plan / placement |
| `PUT` | `/api/plans/{id}/calendar` | Set a calendar multiplier (promo day, holiday) |
| `GET` | `/api/plans/{id}/pacing` | Seasonal pacing, straight-line comparison, depletion forecast with range, daily curve |
| `GET` | `/api/plans/{id}/reconciliation` | Provisional vs reported spend, versions, late revisions |
| `GET` | `/api/plans/{id}/funnel` | Funnel by placement and creative + reallocation recommendation |
| `POST` | `/api/plans/{id}/rebalance` | Apply the recommendation (AdFlow + platform budgets) |
| `GET` | `/api/incidents` · `POST /api/incidents/{id}/resolve` | Circuit breaker incidents · resume the campaign |
| `GET` | `/api/events/recent`, `/api/leads/recent` | Live feeds |
| `POST` | `/api/sync` | Pull platforms + CRM now (Celery task) |
| `POST` | `/api/sandbox/attack` | Demo: inject bot traffic on a campaign |

## Tests

59 pytest tests: domain rules (forecast, profile learning, breaker, reconciliation, screening, allocation),
the sandbox and every platform's payload round trip, the Kafka codec and dead-lettering, use-case flows (idempotent
re-pull, breaker trip and resume, parked out-of-order statuses, rebalance), HTTP integration of the API on a SQL
database, and the HTTP gateway against the sandbox API (auth, pause/enable/budget per platform).

## Stack

Python 3.12 · FastAPI · Pydantic v2 · SQLAlchemy 2.0 async · PostgreSQL 16 · Kafka 3.8 (aiokafka) · Celery 5 · Redis 7 ·
httpx · Docker Compose · pytest · Pyodide (demo)

## License

MIT

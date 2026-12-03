/* AdFlow dashboard. Backend = REST API, or (static demo) the Python facade running in Pyodide. */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const CH = { google_ads: "Google Ads", meta: "Meta", tiktok: "TikTok" };
  const STATUS = { on_track: "On track", under: "Underpacing", over: "Overpacing", overspent: "Overspent", not_started: "Not started", completed: "Completed" };
  let currency = "EUR";
  const money = (v, d = 0) => v == null ? "–" : new Intl.NumberFormat("en-IE", { style: "currency", currency, maximumFractionDigits: d, minimumFractionDigits: d }).format(Number(v));
  const pct = (v, d = 0) => v == null ? "–" : `${(Number(v) * 100).toFixed(d)}%`;
  const num = (v) => v == null ? "–" : Number(v).toLocaleString("en-IE");
  const dt = (s, withTime = true) => {
    if (!s) return "–";
    const d = new Date(s);
    return d.toLocaleString("en-GB", withTime ? { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" } : { day: "numeric", month: "short" });
  };

  // ---------------------------------------------------------------- backends
  function httpBackend() {
    let planId = null;
    const get = async (p) => { const r = await fetch(p); if (!r.ok) throw new Error(`${r.status} ${p}`); return r.json(); };
    const post = async (p, body) => {
      const r = await fetch(p, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.detail ? JSON.stringify(d.detail) : r.status);
      return d;
    };
    return {
      demo: false,
      async init() { const plans = await get("/api/plans"); planId = plans[0] && plans[0].id; return plans; },
      clock: () => get("/api/clock"),
      pacing: () => get(`/api/plans/${planId}/pacing`),
      funnel: () => get(`/api/plans/${planId}/funnel`),
      reconciliation: () => get(`/api/plans/${planId}/reconciliation`),
      incidents: () => get("/api/incidents"),
      resolve: (id) => post(`/api/incidents/${id}/resolve`, { note: "resolved from dashboard" }),
      rebalance: () => post(`/api/plans/${planId}/rebalance`),
      attack: (ext) => post("/api/sandbox/attack", { external_id: ext }),
      sandboxState: () => get("/api/sandbox/state"),
      recentSpend: () => get("/api/events/recent?limit=25"),
      recentLeads: () => get("/api/leads/recent?limit=25"),
      sync: () => post("/api/sync"),
    };
  }

  // ---------------------------------------------------------------- state
  let api, tab = "pacing", selected = null, lastPacing = null, lastIncidents = [], busy = false;
  let playing = true, cycle = 0;

  function setTab(t) {
    tab = t;
    document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === t));
    ["pacing", "leads", "breaker", "recon"].forEach((p) => { $(`panel-${p}`).hidden = p !== t; });
    refresh(true);
  }

  // ---------------------------------------------------------------- render: pacing
  function renderPacing(r) {
    lastPacing = r;
    currency = r.currency;
    $("plan-name").textContent = r.name;
    $("plan-meta").textContent = `${r.client} · ${r.placements.length} placements · ${r.calendar.length} calendar days`;
    $("clock").textContent = new Date(r.now).toLocaleString("en-GB", { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
    $("k-budget").textContent = money(r.total_budget);
    $("k-spend").textContent = money(r.total_spend);
    $("k-spend-sub").textContent = `plan expected ${money(r.total_expected)}`;
    $("k-proj").textContent = money(r.total_projected);
    const diff = Number(r.total_projected) - Number(r.total_budget);
    $("k-proj-sub").innerHTML = `<span class="${diff > 0 ? "down" : "up"}">${diff > 0 ? "+" : ""}${money(diff)}</span> vs budget`;

    $("pacing-rows").innerHTML = r.placements.map((p) => {
      const b = Number(p.budget);
      const w = (v) => Math.min(100, (Number(v) / b) * 100);
      const range = p.depletion_earliest && p.depletion_latest && p.depletion_earliest.slice(0, 10) !== p.depletion_latest.slice(0, 10)
        ? `<div class="bar-label">range ${dt(p.depletion_earliest, false)} – ${dt(p.depletion_latest, false)}</div>` : "";
      const runs = p.status === "overspent" ? `<span class="chip overspent">over budget</span>`
        : p.depletion_at ? `<b>${dt(p.depletion_at)}</b>${range}` : `<span class="muted">won't run out · ends at ${money(p.projected_spend)}</span>`;
      const lin = p.linear_depletion_at ? dt(p.linear_depletion_at) : "won't run out";
      return `<tr class="click ${selected === p.placement_id ? "sel" : ""}" data-id="${p.placement_id}">
        <td><strong>${esc(p.name)}</strong><div class="bar-label">${CH[p.channel]} · learned ${p.days_learned} d of profile</div></td>
        <td><div class="bar"><div class="fill ${p.status === "overspent" ? "bad" : ""}" style="width:${w(p.actual_spend)}%"></div>
          <div class="mark" style="left:calc(${w(p.expected_spend)}% - 1px)"></div><div class="mark linear" style="left:calc(${w(p.linear_expected_spend)}% - 1px)"></div></div>
          <div class="bar-label">${money(p.actual_spend)} of ${money(p.budget)} · plan ${money(p.expected_spend)}</div></td>
        <td class="num">${pct(p.pacing_ratio)}<div class="bar-label">line ${pct(p.linear_pacing_ratio)}</div></td>
        <td><span class="chip ${p.status}">${STATUS[p.status]}</span>${p.linear_status !== p.status ? `<div class="bar-label">line: ${STATUS[p.linear_status]}</div>` : ""}</td>
        <td>${runs}</td>
        <td class="muted">${lin}</td></tr>`;
    }).join("");
    const fa = r.linear_false_alarms;
    $("pacing-note").innerHTML = fa.length
      ? `Straight-line pacing would raise a false alarm right now for <b>${fa.map(esc).join(", ")}</b>: delivery is quiet at this hour/day, which the seasonal plan expects.`
      : "Seasonal plan = learned hour-of-week delivery profile × calendar multipliers. Status thresholds: under 90% / over 110% of plan.";
    document.querySelectorAll("#pacing-rows tr").forEach((tr) => tr.addEventListener("click", () => { selected = tr.dataset.id; renderPacing(lastPacing); }));
    if (!selected && r.placements.length) selected = r.placements.find((p) => p.status !== "on_track")?.placement_id || r.placements[0].placement_id;
    renderChart(r.placements.find((p) => p.placement_id === selected) || r.placements[0], r);
  }

  function renderChart(p, r) {
    if (!p) return;
    $("chart-title").textContent = `Forecast · ${p.name}`;
    const W = 920, H = 280, L = 62, R = 16, T = 16, B = 30;
    const pts = p.curve;
    const maxY = Math.max(Number(p.budget), ...pts.map((c) => Number(c.projected_high || 0)), ...pts.map((c) => Number(c.planned_cum))) * 1.08;
    const x = (i) => L + (i + 1) * ((W - L - R) / pts.length);
    const y = (v) => T + (H - T - B) * (1 - Number(v) / maxY);
    const line = (key) => pts.map((c, i) => c[key] == null ? null : `${x(i)},${y(c[key])}`).filter(Boolean).join(" ");
    const cal = new Map(r.calendar.map((c) => [c.day, c]));
    let svg = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="cumulative spend forecast">`;
    pts.forEach((c, i) => {
      if (cal.has(c.day)) svg += `<rect x="${x(i) - (W - L - R) / pts.length}" y="${T}" width="${(W - L - R) / pts.length}" height="${H - T - B}" fill="var(--cal)"><title>${esc(cal.get(c.day).label)} ×${cal.get(c.day).multiplier}</title></rect>`;
    });
    for (let k = 0; k <= 4; k++) {
      const v = (maxY / 4) * k;
      svg += `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" stroke="var(--line)"/><text x="${L - 8}" y="${y(v) + 4}" text-anchor="end">${money(v)}</text>`;
    }
    pts.forEach((c, i) => { if (i % 3 === 0) svg += `<text x="${x(i)}" y="${H - 10}" text-anchor="middle">${dt(c.day, false)}</text>`; });
    svg += `<line x1="${L}" x2="${W - R}" y1="${y(p.budget)}" y2="${y(p.budget)}" stroke="var(--bad)" stroke-dasharray="5 4"/><text x="${W - R}" y="${y(p.budget) - 6}" text-anchor="end">budget ${money(p.budget)}</text>`;
    const band = pts.map((c, i) => c.projected_high == null ? null : `${x(i)},${y(c.projected_high)}`).filter(Boolean);
    const bandLow = pts.map((c, i) => c.projected_low == null ? null : `${x(i)},${y(c.projected_low)}`).filter(Boolean).reverse();
    if (band.length) svg += `<polygon points="${band.concat(bandLow).join(" ")}" fill="var(--band)"/>`;
    svg += `<polyline points="${line("planned_cum")}" fill="none" stroke="var(--plan)" stroke-width="1.5"/>`;
    svg += `<polyline points="${line("projected_cum")}" fill="none" stroke="var(--actual)" stroke-width="2" stroke-dasharray="6 4"/>`;
    svg += `<polyline points="${line("actual_cum")}" fill="none" stroke="var(--actual)" stroke-width="2.5" style="filter:drop-shadow(0 0 6px rgba(255,122,26,.7))"/>`;
    if (p.depletion_at && p.status !== "overspent") {
      const i = pts.findIndex((c) => c.day === p.depletion_at.slice(0, 10));
      if (i >= 0) svg += `<line x1="${x(i)}" x2="${x(i)}" y1="${T}" y2="${H - B}" stroke="var(--bad)"/><text x="${x(i) - 4}" y="${T + 12}" text-anchor="end">runs out ${dt(p.depletion_at, false)}</text>`;
    }
    $("chart").innerHTML = svg + "</svg>";
  }

  // ---------------------------------------------------------------- render: leads
  function renderFunnel(f) {
    const t = f.total;
    $("k-cpql").textContent = t.cost_per_qualified ? money(t.cost_per_qualified, 2) : "–";
    $("k-cpql-sub").textContent = `${num(t.qualified)} qualified of ${num(t.leads)} leads (7 d)`;
    const stages = [
      ["Leads", t.leads, null, null],
      ["Passed junk filter", t.passed, t.pass_rate, "of leads"],
      ["Qualified by sales", t.qualified, t.qualification_rate, "of passed"],
      ["Customers", t.won, t.win_rate, "of qualified"],
    ];
    $("funnel-strip").innerHTML = stages.map(([name, n, rate, of]) => `<div class="stage"><div class="muted small">${name}</div>
      <div class="n">${num(n)}</div><div class="rate">${rate == null ? `cost ${money(t.cost_per_lead, 2)} / lead` : `${rate}% ${of}`}</div>
      <div class="bar"><div class="fill" style="width:${t.leads ? (n / t.leads) * 100 : 0}%"></div></div></div>`).join("");

    const rows = [];
    f.placements.forEach((p) => {
      rows.push(`<tr><td><strong>${esc(p.label)}</strong><div class="bar-label">${CH[p.channel]} · spend ${money(p.spend)}</div></td>
        <td class="num">${num(p.leads)}</td><td class="num">${p.pass_rate ?? "–"}%</td><td class="num">${num(p.qualified)} <span class="muted">(${p.qualification_rate ?? "–"}%)</span></td>
        <td class="num">${money(p.cost_per_lead, 2)}</td><td class="num"><b>${money(p.cost_per_qualified, 2)}</b></td>
        <td class="num">${money(p.cost_per_customer)}</td><td class="num">${p.roas ?? "–"}</td><td></td></tr>`);
      (f.creatives[p.key] || []).forEach((c) => rows.push(`<tr class="sub"><td>${esc(c.label)}</td><td class="num">${num(c.leads)}</td>
        <td class="num">${c.pass_rate ?? "–"}%</td><td class="num">${num(c.qualified)} (${c.qualification_rate ?? "–"}%)</td><td></td><td></td><td></td>
        <td></td><td><span class="chip ${c.advice}">${c.advice}</span> <span class="muted">P(best) ${pct(c.p_best_in_placement)}</span></td></tr>`));
    });
    $("funnel-rows").innerHTML = rows.join("");

    const a = f.allocation;
    $("alloc-note").textContent = a.note;
    $("btn-rebalance").disabled = !a.actionable;
    $("alloc-rows").innerHTML = a.rows.map((r) => `<tr><td><strong>${esc(r.name)}</strong><div class="bar-label">${CH[r.channel]} · ${r.qualified} qualified · ${money(r.cost_per_qualified, 2)} each</div></td>
      <td class="num">${r.efficiency.toFixed(2)}×</td><td class="num">${pct(r.p_best)}</td>
      <td class="num">${money(r.current_remaining)}<div class="bar-label">${money(r.current_daily)}/day</div></td>
      <td class="num">${money(r.recommended_remaining)}<div class="bar-label">${money(r.recommended_daily)}/day</div></td>
      <td class="num ${r.change_pct > 0 ? "up" : r.change_pct < 0 ? "down" : ""}">${r.change_pct > 0 ? "+" : ""}${r.change_pct}%</td>
      <td class="small">${esc(r.reason)}</td></tr>`).join("");
  }

  function renderLeads(leads) {
    $("lead-feed").innerHTML = leads.map((l) => {
      const st = l.passed_screening ? l.crm_status : "junk";
      return `<li><span class="chip ${l.passed_screening ? (l.crm_status === "won" ? "boost" : l.crm_status === "disqualified" ? "ghost" : "keep") : "junk"}">${esc(st)}</span>
        <span>${esc(l.creative_id)} · ${CH[l.channel]}<br><span class="muted small">${dt(l.created_at)} · form ${l.form_seconds}s${l.junk_reasons.length ? " · " + l.junk_reasons.map(esc).join(", ") : ""}</span></span>
        <span class="amt">${Number(l.value) ? money(l.value) : ""}</span></li>`;
    }).join("") || `<li class="muted">No leads yet.</li>`;
  }

  // ---------------------------------------------------------------- render: breaker
  function renderIncidents(list) {
    lastIncidents = list;
    const saved = list.reduce((s, i) => s + Number(i.estimated_savings), 0);
    $("k-saved").textContent = money(saved);
    const open = list.filter((i) => i.status === "open").length;
    $("k-saved-sub").textContent = `${list.length} incident${list.length === 1 ? "" : "s"}, ${open} open`;
    $("tab-inc").hidden = !open;
    $("tab-inc").textContent = open;
    const names = Object.fromEntries((lastPacing?.placements || []).map((p) => [p.external_id, p.name]));
    $("incidents").innerHTML = list.map((i) => `<li><span class="chip ${i.status}">${i.status}</span>
      <span><b>${esc(names[i.external_id] || i.external_id)}</b>: ${esc(i.note)}<br>
      <span class="muted small">${dt(i.opened_at)} · window ${money(i.window_spend, 2)} vs normal ${money(i.normal_window_spend, 2)} ·
      ${i.platform_paused ? "paused on platform" : "PAUSE FAILED, act manually"} · est. saved ${money(i.estimated_savings)}</span></span>
      <span>${i.status === "open" ? `<button class="btn small" data-resolve="${i.id}">Resolve &amp; resume</button>` : `<span class="muted small">resumed ${dt(i.resolved_at)}</span>`}</span></li>`).join("")
      || `<li class="muted">No incidents. Trigger a bot attack on the left to see the breaker trip.</li>`;
    document.querySelectorAll("[data-resolve]").forEach((b) => b.addEventListener("click", async () => {
      b.disabled = true; await api.resolve(b.dataset.resolve); refresh(true);
    }));
  }

  function renderSandbox(s) {
    $("sb-rows").innerHTML = s.campaigns.map((c) => `<tr><td><strong>${esc(c.name)}</strong><div class="bar-label">${CH[c.channel]} · ${esc(c.external_id)}</div></td>
      <td>${c.paused ? `<span class="chip paused">paused</span>` : `<span class="chip active">active</span>`}${c.attack_until ? `<div class="bar-label down">bot traffic until ${dt(c.attack_until)}</div>` : ""}</td>
      <td class="num">${money(c.daily_budget)}</td>
      <td><button class="btn small danger" data-attack="${esc(c.external_id)}" ${c.attack_until ? "disabled" : ""}>Attack</button></td></tr>`).join("");
    document.querySelectorAll("[data-attack]").forEach((b) => b.addEventListener("click", async () => {
      b.disabled = true; await api.attack(b.dataset.attack); refresh(true);
    }));
  }

  function renderSpend(events) {
    const names = Object.fromEntries((lastPacing?.placements || []).map((p) => [p.external_id, p.name]));
    $("spend-feed").innerHTML = events.map((e) => `<li><span class="chip ch">${CH[e.channel]}</span>
      <span>${esc(names[e.external_id] || e.external_id)}<br><span class="muted small">${dt(e.period_start)} · ${num(e.impressions)} impr · ${num(e.clicks)} clicks</span></span>
      <span class="amt">${money(e.spend, 2)}</span></li>`).join("") || `<li class="muted">No spend yet.</li>`;
  }

  // ---------------------------------------------------------------- render: reconciliation
  function renderRecon(r) {
    const s = r.summary;
    $("r-prov").textContent = money(s.provisional_total);
    $("r-ledger").textContent = money(s.ledger_total);
    $("r-delta").innerHTML = `<span class="${Number(s.restated_delta) < 0 ? "up" : "down"}">${money(s.restated_delta)}</span>`;
    $("r-open").textContent = s.unsettled_rows;
    $("r-late").textContent = s.late_revisions;
    $("recon-rows").innerHTML = r.rows.map((x) => `<tr><td>${dt(x.day, false)}</td><td>${esc(x.name)}</td>
      <td class="num">${money(x.provisional_spend, 2)}</td><td class="num">${x.reported_spend == null ? "–" : money(x.reported_spend, 2)}</td>
      <td class="num ${x.delta < 0 ? "up" : x.delta > 0 ? "down" : ""}">${x.delta == null ? "–" : `${money(x.delta, 2)} <span class="muted">(${x.delta_pct}%)</span>`}</td>
      <td class="num">${x.versions}</td><td class="small">${esc(x.last_reason || "–")}</td>
      <td><span class="chip ${x.status}">${x.status}</span>${x.late_revision ? ' <span class="chip late">late revision</span>' : ""}</td></tr>`).join("");
  }

  // ---------------------------------------------------------------- loop
  async function refresh(force = false) {
    if (busy && !force) return;
    busy = true;
    try {
      renderPacing(await api.pacing());
      renderIncidents(await api.incidents());
      if (tab === "leads" || cycle % 4 === 0 || force) renderFunnel(await api.funnel());
      if (tab === "leads") renderLeads(await api.recentLeads());
      if (tab === "breaker") { renderSandbox(await api.sandboxState()); renderSpend(await api.recentSpend()); }
      if (tab === "recon") renderRecon(await api.reconciliation());
    } catch (err) {
      console.error(err);
    } finally {
      busy = false;
    }
  }

  async function demoLoop() {
    if (playing && !busy) {
      busy = true;
      try { await api.tick(Number($("speed").value)); } catch (e) { console.error(e); }
      busy = false;
      cycle++;
      await refresh();
    }
    setTimeout(demoLoop, 1000);
  }

  async function main() {
    document.querySelectorAll(".tab").forEach((b) => b.addEventListener("click", () => setTab(b.dataset.tab)));
    if (window.AdFlowDemoBoot) {
      $("demo-banner").hidden = false;
      $("loader").hidden = false;
      $("demo-controls").hidden = false;
      $("docs-link").removeAttribute("href");
      $("docs-link").textContent = "API docs (at /docs with the backend running)";
      try {
        api = await window.AdFlowDemoBoot((msg) => { $("loader-text").textContent = msg; });
      } catch (err) {
        $("loader-text").textContent = `Demo failed to start: ${String(err.message || err).split("\n").slice(-3).join(" ")}`;
        throw err;
      }
      $("loader").hidden = true;
    } else {
      api = httpBackend();
    }
    await api.init();
    await refresh(true);
    $("btn-sync").addEventListener("click", async () => { await api.sync(); refresh(true); });
    $("btn-rebalance").addEventListener("click", async () => {
      $("btn-rebalance").disabled = true;
      const res = await api.rebalance();
      $("rebalance-status").innerHTML = res.applied
        ? `Applied: ${res.changes.map((c) => `${esc(c.name)} ${money(c.old_budget)} → ${money(c.new_budget)}`).join(" · ")}`
        : esc(res.note || "nothing to change");
      refresh(true);
    });
    if (api.demo) {
      $("btn-play").addEventListener("click", () => { playing = !playing; $("btn-play").textContent = playing ? "⏸ Pause" : "▶ Play"; });
      demoLoop();
    } else {
      setInterval(() => { cycle++; refresh(); }, 5000);
    }
  }

  main();
})();

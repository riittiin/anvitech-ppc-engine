"use strict";

// Per-rule tab metadata.
const RULES = {
  rule1: { n: 1, title: "Consolidate" },
  rule2: { n: 2, title: "Sort by delivery date" },
  rule3: { n: 3, title: "Smart priority (slack)" },
  rule4: { n: 4, title: "Setup time" },
  rule5: { n: 5, title: "Overlap mode" },
  rule6: { n: 6, title: "Machine schedule" },
  rule7: { n: 7, title: "Daily entry" },
  rule8: { n: 8, title: "Plan (book → remaining qty)" },
};
const ORDER = ["rule1","rule2","rule3","rule4","rule5","rule6","rule7","rule8"];
// Only two per-rule tabs are shown: Rule 6 (Allocate to machines — where the user
// downloads the schedule) and Rule 7 (Capture actuals — the feedback entry). Rules
// 1–5 and Rule 8 still run in the backend (the trace computes them; Rule 8 = the Plan
// over the order book, also shown on the Orders tab + triggered by the Plan button)
// but are HIDDEN from the UI. Add a key back here to re-show its tab. Frontend-only.
const VISIBLE_TABS = ["rule6", "rule7"];

let currentTrace = null;
let currentGantt = null;
let currentOrders = null;     // {columns, rows} from /run or /orders
let currentExpected = null;   // {"SO\x1fITEM": "YYYY-MM-DD"} from /run's expected_end (Task 9)
let optimizeMeta = null;      // /run's optimize_meta: applied optimization + staleness
let autoNote = null;          // /run's auto_note: scheduled optimization's latest note ({text, at} or null)
let queueNote = null;         // /run's queue_note: arrival-queue status (informational, or a
                               // plain-English reason the queue could not be honoured this plan)
let optimizePollTimer = null; // /optimize/status polling handle
let ITEMS = null;
let ganttDayWidth = 200;   // px per day column (Gantt is day-level, no hour detail)
let currentRole = null;   // set from /me; unknown until then (every check treats it as not admin)
let currentConfig = null;   // /run's config (both roles) — feeds the status strip's plan basis
let planEverLoaded = false; // true once the first /run response (success or failure) lands —
                             // distinguishes "still loading" from a genuinely empty plan
let bootLoadingTimer = null;
let optimizePollFailures = 0;   // consecutive failed /optimize/status polls
let commitmentEnabled = false;  // from /me — are the Committed/Open lanes shown at all?

// ---- Add New Orders (2026-09-08) ----
let noLines = [];      // local editable rows: [{so_no, item_code, qty, error}]
let noSoPrefix = "";   // this financial year's SO prefix ("26-27SO"); a new line starts with it
let noItems = [];      // [{item_code, item_name}] — every item with a routing, for the dropdown
let noQuote = null;    // the last /new-orders/quote response (for "I need one earlier")
let laterPreviewed = null; // the dates the director actually previewed; Add sends exactly these
let quoteStamp = null; // the quote's plan fingerprint — required by /new-orders/add

// ---- View router ----
// Six destinations, one visible at a time. Each maps to an existing render call
// (the old per-rule tab machinery, absorbed into a fixed nav). `mountFor` returns
// the per-view content div so the unchanged render functions write to the right spot.
const VIEWS = ["orders", "neworders", "schedule", "gantt", "entry", "analytics", "itemmaster", "profitloss", "settings"];
let activeView = "orders";
// The last Done outcome, kept in state: runPlan re-renders Daily Entry, which would
// otherwise wipe the status line the moment the update succeeded.
let lastDoneStatus = "";

const $ = (id) => document.getElementById(id);
const setStatus = (m, isError = false) => {
  const el = $("status");
  el.textContent = m;
  el.title = m;   // full message on hover — the line itself is truncated for long text
  el.classList.toggle("status-error", !!isError);
};

// ---- Boot-loading banner (fixed in index.html; removed/updated once the first
// plan lands) — distinguishes "still loading" (a cold Render instance waking
// up) from "broken". See boot() below for the 5s "still loading" bump.
function bootLoadingSuccess() {
  const el = $("boot-loading");
  if (el) el.remove();
  if (bootLoadingTimer) { clearTimeout(bootLoadingTimer); bootLoadingTimer = null; }
}
function bootLoadingError(msg) {
  const el = $("boot-loading");
  if (el) { el.textContent = msg; el.classList.add("boot-error"); }
  if (bootLoadingTimer) { clearTimeout(bootLoadingTimer); bootLoadingTimer = null; }
}

function mountFor(key) {
  if (key === "orders") return $("orders-mount");
  if (key === "gantt") return $("gantt-mount");
  if (key === "analytics") return $("analytics-mount");
  if (key === "rule6" || key === "schedule") return $("schedule-mount");
  if (key === "rule7" || key === "entry") return $("entry-mount");
  return $("tab-content");
}

// Render the content for a view using the existing render functions.
function renderView(v) {
  if (v === "orders") renderOrders();
  else if (v === "neworders") renderNewOrders();
  else if (v === "schedule") renderTab("rule6");
  else if (v === "gantt") renderGantt();
  else if (v === "entry") renderTab("rule7");
  else if (v === "analytics") renderAnalytics();
  else if (v === "itemmaster") renderItemMaster();
  else if (v === "profitloss") renderProfitLoss();
  // "settings" is static markup (cards wired once at boot) — nothing to render.
}

function showView(v, push) {
  if (!VIEWS.includes(v)) v = "orders";
  // Add New Orders is genuinely admin-only (a director's decision) — unlike every other tab, it must not be reachable by URL hash
  // either. The nav link is already .admin-only CSS-hidden (see style.css); this
  // closes the other door (2026-08-09 lesson: a role gate belongs on every entry
  // point, not just the one a mouse click goes through).
  if (v === "neworders" && !newOrdersAllowed()) v = "orders";
  // Item Process Master is admin only too (owner, 2026-10-06): same door closed.
  if (v === "itemmaster" && currentRole !== "admin") v = "orders";
  if (v === "profitloss" && currentRole !== "admin") v = "orders";
  // The last Done outcome belongs to this visit to Daily Entry only.
  if (activeView === "entry" && v !== "entry") lastDoneStatus = "";
  // Item Process Master: leaving with unsaved edits asks first. Saying no keeps
  // the tab (and puts the hash back, if the move came from the address bar).
  if (activeView === "itemmaster" && v !== "itemmaster" && imDraft) {
    if (!imLeaveOk()) {
      if (location.hash.replace(/^#/, "") !== "itemmaster") history.replaceState(null, "", "#itemmaster");
      return;
    }
    imDraft = null;
  }
  // Every OTHER tab is open to every role (2026-08-09 role-parity fix). Analytics
  // used to be admin-only (owner rule, 2026-07-27) — nav link CSS-hidden AND a
  // redirect here — but a director compared the two logins and asked for them to
  // match. It is a read-only view of the plan both roles already hold, so nothing
  // new is exposed by showing it. Settings likewise shows Operators & shifts /
  // Absences read-only to the user role (the truly admin-only sections inside it —
  // Plan settings — are their own admin-only cards).
  activeView = v;
  try { localStorage.setItem("anvitech-view", v); } catch (e) { /* private mode */ }
  document.querySelectorAll(".view").forEach((s) => s.classList.toggle("active", s.id === "view-" + v));
  document.querySelectorAll(".nav-item").forEach((n) => n.classList.toggle("active", n.dataset.view === v));
  renderView(v);
  if (push && location.hash.replace(/^#/, "") !== v) location.hash = v;
}

function lastView() {
  let v;
  try { v = localStorage.getItem("anvitech-view"); } catch (e) { v = null; }
  return VIEWS.includes(v) ? v : "orders";
}

function onHashChange() {
  const h = location.hash.replace(/^#/, "");
  showView(VIEWS.includes(h) ? h : lastView());
}

function readConfig() {
  // GUARD — Overlap % is owned by Optimize (the sweep contest tunes it and Apply
  // persists the winner). There is no form field for it; its ONLY source is
  // currentConfig, populated by the first /run response. Until then there is NO
  // complete config to send — return null so no caller (present or future) can
  // POST a config that would silently reset the tuned overlap to a default.
  // There is deliberately no fallback value here.
  if (!currentConfig || currentConfig.overlap_percent == null) return null;
  const cfgObj = {
    setup_time_min: Number($("cfg-setup").value),
    overlap_mode: "overlap",   // sequential mode retired — always overlap
    // A settings Save must PRESERVE the optimizer-chosen overlap: echo back the
    // last-loaded config's value (never a form field, never a hardcoded default).
    overlap_percent: currentConfig.overlap_percent,
    apply_operator_logic: $("cfg-operator-logic").checked,
    // split_parallel and balance_operator_load left Settings on 2026-08-05: the LIVE
    // planner never reads either (only the retired classic rule6 does), so a tick box
    // that changes nothing only misleads. Echo the STORED values the same way
    // overlap_percent does above — reading the removed elements would throw and break
    // every Save, and hardcoding false would silently overwrite what is on file.
    split_parallel: currentConfig.split_parallel,
    // Expedite was removed from Settings (measured harmful, and always forced off
    // once optimized ranks are applied): always send 0.
    expedite_window_min: 0,
    balance_operator_load: currentConfig.balance_operator_load,
  };
  // Plan start date (the day scheduling begins). "Start from today" (auto) sends
  // null — the server resolves it to the real current date (IST) on every plan,
  // so a live shop never drifts to a stale date. Unchecked → send the picked ISO
  // date (omitted if blank so the saved/default date is kept). Daily punches still
  // advance the clock past it either way.
  const auto = $("cfg-start-auto");
  if (auto && auto.checked) {
    cfgObj.plan_start_date = null;
  } else {
    const ps = $("cfg-plan-start") && $("cfg-plan-start").value;
    if (ps) cfgObj.plan_start_date = ps;
  }
  return cfgObj;
}

// Today's date as ISO (browser local) — a FALLBACK for the disabled auto-mode
// display only; the authoritative start is the server-resolved IST date carried
// in the /run response (resolved_plan_start, cached below).
function todayIso() {
  const d = new Date(), p = (n) => String(n).padStart(2, "0");
  return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate());
}
let lastResolvedStart = null;   // resolved_plan_start from the latest /run response

function updatePlanStartEcho() {
  const auto = $("cfg-start-auto"), inp = $("cfg-plan-start"), e = $("cfg-plan-start-echo");
  const isAuto = !!(auto && auto.checked);
  if (inp) {
    inp.disabled = isAuto;             // auto mode: the picker is display-only
    if (isAuto) inp.value = lastResolvedStart || todayIso();  // server IST today
  }
  const v = inp && inp.value;
  if (e) e.textContent = v ? "= " + isoToDdmmyyyy(v) : "";
}

// ---- Session / role ----
// Learn who we are. Default to the least-privileged role on any failure, and
// send the browser to the login page if the session is gone.
async function initSession() {
  try {
    const res = await fetch("/me");
    if (res.status === 401) { window.location = "/login"; return; }
    const me = await res.json();
    currentRole = me.role === "admin" ? "admin" : "user";
    // Commit/uncommit lanes are hidden for now (2026-08-04 — the directors don't
    // want them yet). The server owns the switch and reports it here, so the
    // buttons/columns and the endpoints can never disagree about whether the
    // feature exists. Flipping COMMITMENT_FEATURE_ENABLED in api/main.py brings
    // the whole thing back with no frontend change.
    commitmentEnabled = me.commitment_enabled === true;
    renderSessionInfo(me.username, currentRole);
  } catch (e) {
    currentRole = "user";
    commitmentEnabled = false;   // fail closed: never show a control we can't confirm
  }
  // Fail closed: drop the default "role-pending" gate (CSS hides .admin-only for
  // it too) and apply the real one — an admin control never flashes visible to
  // a user account while the role is still in flight.
  document.body.classList.remove("role-pending");
  document.body.classList.toggle("role-user", currentRole !== "admin");
}

function renderSessionInfo(username, role) {
  const el = $("session-info");
  if (!el) return;
  const label = role === "admin" ? "Admin" : "User";
  el.innerHTML = `Signed in as <strong>${escapeHtml(username || "")}</strong> · ${escapeHtml(label)} `
    + `<form method="post" action="/logout" class="logout-form"><button type="submit">Logout</button></form>`;
}

// Reflect the (server) SAVED plan config back into the admin's config bar so it
// shows the last-saved plan settings. `resolvedStart` (response key
// resolved_plan_start) = the ISO date the server's plan clock actually started
// from — shown in the disabled picker when auto ("start from today") is on.
function applyConfig(cfg, resolvedStart) {
  if (!cfg) return;
  const setVal = (id, v) => { const el = $(id); if (el && v !== undefined && v !== null) el.value = v; };
  const setSel = (id, v) => { const el = $(id); if (el && v !== undefined && v !== null) el.value = v; };
  // null plan_start_date = auto ("start from today"): tick the box, show the
  // server-resolved start (IST today; browser-local today as a fallback).
  const _auto = $("cfg-start-auto");
  const _isAuto = (cfg.plan_start_date === null || cfg.plan_start_date === undefined);
  if (_auto) _auto.checked = _isAuto;
  if (resolvedStart) lastResolvedStart = resolvedStart;
  setVal("cfg-plan-start", _isAuto ? (resolvedStart || todayIso()) : cfg.plan_start_date);
  updatePlanStartEcho();
  setVal("cfg-setup", cfg.setup_time_min);
  // Overlap % is read-only (Optimize owns it): reflect the saved value into the
  // info line rather than an editable input.
  const ov = $("cfg-overlap-info");
  if (ov && cfg.overlap_percent != null) ov.textContent = cfg.overlap_percent;
  const ms = $("cfg-machineset-info");
  if (ms) ms.textContent = cfg.flexible_machines ? "Allotted + Suggested" : "Allotted only";
  const ol = $("cfg-operator-logic");
  if (ol) ol.checked = !!cfg.apply_operator_logic;
  // No cfg-split-parallel / cfg-balance-ops elements any more (removed 2026-08-05,
  // see readConfig) — their stored values ride along untouched, nothing to paint.
}

// ---- Plan (Run + Rerun unified) ----
// persist=true only on the admin's explicit Plan click (saves the config so every
// login sees the same plan). Auto-load and the user role pass persist=false.
async function runPlan(persist = false) {
  // readConfig() is null until boot's first /run has populated currentConfig
  // (the only source of the optimizer-tuned overlap). A save in that window
  // would persist an incomplete config — block it; the admin just retries.
  const cfg = readConfig();
  if (persist && cfg === null) {
    setStatus("Plan is still loading, try again in a moment.", true);
    return;
  }
  const runBtn = $("run-btn");
  const runBtnLabel = runBtn ? runBtn.textContent : null;
  if (runBtn) { runBtn.disabled = true; runBtn.textContent = "Saving & re-planning…"; }
  setStatus("Planning…");
  try {
    // With no complete config yet (pre-boot refresh), send none: the server
    // plans with its saved config (or defaults) and nothing is persisted.
    const body = { persist: !!persist };
    if (cfg !== null) body.config = cfg;
    const res = await fetch("/run", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (res.status === 401) { window.location = "/login"; return; }
    if (!res.ok) {
      setStatus("Error: " + (await res.text()), true);
      bootLoadingError("Could not reach the server. Check your connection and reload the page.");
      return;
    }
    const data = await res.json();
    currentTrace = data.trace;
    currentGantt = data.gantt || null;
    currentOrders = data.orders || null;
    currentExpected = data.expected_end || null;
    optimizeMeta = data.optimize_meta || null;
    autoNote = data.auto_note || null;
    queueNote = data.queue_note || null;
    currentConfig = data.config || null;
    if (data.resolved_plan_start) lastResolvedStart = data.resolved_plan_start;
    if (currentRole === "admin" && data.config) applyConfig(data.config, data.resolved_plan_start);
    renderReport(data.report);
    renderFixedPlanAlerts(data.fixed_plan_alerts);
    renderOptimizeBanner();
    renderAutoNote();
    renderStatusStrip();
    renderView(activeView);
    setStatus("Plan " + data.run_id + " complete.");
    bootLoadingSuccess();
  } catch (e) {
    setStatus("Request failed: " + e.message, true);
    bootLoadingError("Could not reach the server. Check your connection and reload the page.");
  } finally {
    planEverLoaded = true;
    if (runBtn) { runBtn.disabled = false; runBtn.textContent = runBtnLabel; }
  }
}

// ---- Optimize (admin: search for a better job sequence; banner for everyone) ----
function fmtMetrics(m) {
  if (!m) return "-";
  return `${m.makespan_days} days · ${m.late_orders}/${m.orders} late · ${m.total_late_days} late-days`;
}

function isoToDisplayDateTime(iso) {       // "2026-07-13T10:04:00" -> "13-07-2026 10:04"
  const s = String(iso || "");
  const [d, t] = s.split("T");
  return d ? isoToDdmmyyyy(d) + (t ? " " + t.slice(0, 5) : "") : s;
}

// Shared wording for the "delivery dates moved since the applied optimization"
// warning — rendered in both the Optimize panel (next to the Optimize button)
// and the status strip, so the two can never drift.
function datesChangedWarningText(meta) {
  if (!meta || !meta.dates_changed) return null;
  const n = meta.dates_changed_count || 0;
  return `${n} order${n === 1 ? "" : "s"} ${n === 1 ? "has" : "have"} a delivery `
    + "date that changed since the last Optimize. The job order was worked out "
    + "before that change. Press Optimize to plan with the new dates.";
}

function renderOptimizeBanner() {
  const b = $("optimize-banner");
  if (!b) return;
  if (!optimizeMeta || !optimizeMeta.active) { b.classList.add("hidden"); b.innerHTML = ""; return; }
  b.classList.remove("hidden");
  let h = `Using a saved better job order (found ${escapeHtml(isoToDisplayDateTime(optimizeMeta.saved_at))})`;
  if (optimizeMeta.uncovered > 0) {
    h += ` · <span class="pill-pending">${optimizeMeta.uncovered} new order(s) came in since. ` +
         `run Optimize again for the best plan</span>`;
  }
  if (optimizeMeta.inputs_changed) {
    h += ` · <span class="pill-pending">Your settings, machines, holidays or item routings ` +
         `changed since this search ran. The numbers shown may be old. Press ` +
         `Optimize again to refresh them</span>`;
  }
  const datesWarn = datesChangedWarningText(optimizeMeta);
  if (datesWarn) {
    h += ` · <span class="pill-pending">${datesWarn}</span>`;
  }
  // The live plan is worse than the number the Optimize panel showed (a change the
  // inputs check can't see — e.g. a code update or a cloud/local gap). Say so plainly.
  if (optimizeMeta.diverged && optimizeMeta.target && optimizeMeta.achieved) {
    const t = optimizeMeta.target, a = optimizeMeta.achieved;
    const bits = [];
    if (a.makespan_days != null && t.makespan_days != null && a.makespan_days - t.makespan_days >= 2)
      bits.push(`${Math.round(a.makespan_days)} days now vs ${Math.round(t.makespan_days)} targeted`);
    if (a.total_late_days != null && t.total_late_days != null && a.total_late_days - t.total_late_days >= 5)
      bits.push(`${Math.round(a.total_late_days)} late-days now vs ${Math.round(t.total_late_days)} targeted`);
    h += ` · <span class="pill-pending">This plan has drifted from the search it was based on` +
         (bits.length ? ` (${bits.join("; ")})` : "") + `. Press Optimize again.</span>`;
  }
  if (currentRole === "admin") {
    h += ` <button id="optimize-clear-btn" class="ghost-btn small">Go back to standard plan</button>`;
  }
  b.innerHTML = h;
  const clr = $("optimize-clear-btn");
  if (clr) clr.onclick = async () => {
    if (!window.confirm("Go back to the standard job order? This undoes the search result you applied and publishes a new plan. Jobs may move to other machines and their dates may change. Continue?")) return;
    const res = await fetch("/optimize/clear", { method: "POST" });
    if (res.ok) { setStatus("Back to the standard plan."); await runPlan(false); }
    else setStatus("Could not undo this: " + (await res.text()), true);
  };
}

// Self-tuning contest's latest note (auto-triggered runs only) — informational,
// no control.
function renderAutoNote() {
  const el = $("auto-note");
  if (!el) return;
  const n = autoNote;
  if (n && n.text) { el.classList.remove("hidden"); el.textContent = n.text; }
  else { el.classList.add("hidden"); el.textContent = ""; }
}

// ---- Status strip (both roles) ----
// One calm line, entirely from data already fetched: order/late counts, the plan
// basis, next shift rotation (admin only), the latest auto-note (collapsible), and
// a colored warning chip for staleness / unstaffed hrs.
function countLateOrders() {
  if (!currentOrders || !currentOrders.rows || !currentExpected) return 0;
  const cols = currentOrders.columns;
  const soI = cols.indexOf("SO No"), itI = cols.indexOf("Item Code");
  const ddI = cols.indexOf("SO Delivery Date"), stI = cols.indexOf("Status");
  if (soI < 0 || ddI < 0) return 0;
  let late = 0;
  currentOrders.rows.forEach((r) => {
    if (stI >= 0 && String(r[stI]) === "Complete") return;   // archived — not "late"
    const key = String(r[soI]) + "\x1f" + String(itI >= 0 ? r[itI] : "");
    const exp = isoToDate(currentExpected[key]);
    const due = ddmmyyyyToDate(r[ddI]);
    if (exp && due && exp > due) late++;
  });
  return late;
}


function renderStatusStrip() {
  const el = $("status-strip");
  if (!el) return;
  const nOrders = currentOrders && currentOrders.rows ? currentOrders.rows.length : 0;
  const nLate = countLateOrders();

  const segs = [];
  segs.push(`<span class="ss-seg"><span class="ss-dot"></span>${nOrders} order${nOrders === 1 ? "" : "s"}</span>`);
  segs.push(`<span class="ss-seg${nLate ? " ss-late" : ""}">${nLate} late</span>`);

  // Plan basis: null start date = "follows today" (server-resolved); else a fixed date.
  const isAuto = currentConfig ? (currentConfig.plan_start_date === null || currentConfig.plan_start_date === undefined) : true;
  const startDisp = isoToDdmmyyyy(lastResolvedStart || todayIso());
  segs.push(isAuto
    ? `<span class="ss-seg">Plan follows today (${escapeHtml(startDisp)})</span>`
    : `<span class="ss-seg">Plan starts ${escapeHtml(isoToDdmmyyyy(currentConfig.plan_start_date))}</span>`);

  // Latest auto-note — collapsible.
  if (autoNote && autoNote.text) {
    segs.push(`<button type="button" class="ss-note" id="ss-note-toggle">▸ note</button>`
      + `<span class="ss-note-text hidden" id="ss-note-text">${escapeHtml(autoNote.text)}</span>`);
  }

  // Warning chip: staleness and/or unstaffed hours (both from the /run response).
  const warns = [];
  if (optimizeMeta && optimizeMeta.inputs_changed) {
    warns.push("Your settings, machines, holidays or item routings changed since the last Optimize. The numbers shown may be old. Press Optimize again.");
  }
  const datesChangedWarn = datesChangedWarningText(optimizeMeta);
  if (datesChangedWarn) warns.push(datesChangedWarn);
  // The arrival queue's status: ordinarily informational (new orders are
  // planned behind the book, as designed) — shown as a plain segment. The one
  // case it needs a real warning is when the engine in force cannot honour
  // the queue at all (the retired classic/flow engines), because then the
  // new orders were planned together with everything else instead, which is
  // the very thing this feature exists to prevent — 2026-09-11 review: this
  // note was returned by the server all along but nothing on screen read it.
  if (queueNote) {
    if (queueNote.includes("could not be planned")) warns.push(queueNote);
    else segs.push(`<span class="ss-seg">${escapeHtml(queueNote)}</span>`);
  }
  const unstaffed = currentTrace && currentTrace.analytics && currentTrace.analytics.headline
    ? currentTrace.analytics.headline.unstaffed_hrs : 0;
  if (unstaffed && unstaffed > 0) {
    warns.push(`${Math.round(unstaffed)} hrs of scheduled work fall in shifts with no free qualified operator. Those shifts need more crew.`);
  }
  let chip = "";
  if (warns.length) {
    chip = `<button type="button" class="ss-chip" id="ss-chip">⚠ ${warns.length} warning${warns.length === 1 ? "" : "s"}</button>`
      + `<div class="ss-chip-detail hidden" id="ss-chip-detail"><ul>${warns.map((w) => `<li>${escapeHtml(w)}</li>`).join("")}</ul></div>`;
  }

  el.innerHTML = `<div class="ss-line">${segs.join("")}${chip}</div>`;

  const nt = $("ss-note-toggle");
  if (nt) nt.onclick = () => {
    const t = $("ss-note-text");
    if (t) { const open = t.classList.toggle("hidden") === false; nt.textContent = (open ? "▾ " : "▸ ") + "note"; }
  };
  const cb = $("ss-chip");
  if (cb) cb.onclick = () => { const d = $("ss-chip-detail"); if (d) d.classList.toggle("hidden"); };
}

function optimizeProgressLine(st) {
  const where = st.mode === "cloud" ? " in the cloud" : "";
  // Before the first plan lands (cloud runner still spinning up ~1-2 min), say so plainly
  // rather than showing a frozen "tried 0".
  if (st.mode === "cloud" && (!st.evals || st.evals === 0)) {
    return "starting on GitHub Actions (spinning up the runner, ~1-2 min)…";
  }
  const tried = `tried ${st.evals} of ${st.budget_evals} plans${where}`;
  let best = "";
  if (st.best && st.best.makespan_days !== undefined) best = `, best so far: ${fmtMetrics(st.best)}`;
  else if (st.best && typeof st.best.score === "number") best = `, best score so far: ${st.best.score}`;
  return tried + best;
}

// Poll the server for progress. CRUCIAL: this must survive a failed poll — Render's
// free tier drops the odd request, and if we stopped polling on the first blip the
// counter would freeze while the search kept running underneath. So on ANY failure we
// simply schedule another attempt (a slightly longer gap) instead of giving up.
function _schedulePoll(ms) {
  clearTimeout(optimizePollTimer);
  optimizePollTimer = setTimeout(pollOptimizeStatus, ms);
}

function _showRunningControls(running) {
  const startBtn = $("optimize-start"), stopBtn = $("optimize-stop");
  if (startBtn) startBtn.disabled = running;
  if (stopBtn) stopBtn.classList.toggle("hidden", !running);
}

// After 3 consecutive failed polls (~15s), say so on the progress line instead
// of silently freezing — the search itself may still be running server-side.
function _pollFailure() {
  optimizePollFailures++;
  if (optimizePollFailures >= 3) {
    const prog = $("optimize-progress");
    if (prog && !/connection hiccup/.test(prog.textContent)) {
      prog.textContent += " (connection is slow, still trying. The search is still running.)";
    }
  }
  _schedulePoll(5000);
}

async function pollOptimizeStatus() {
  let st;
  try {
    const res = await fetch("/optimize/status");
    if (!res.ok) { _pollFailure(); return; }   // transient — try again, don't die
    st = await res.json();
  } catch (e) {
    _pollFailure();                                   // network blip — try again, don't die
    return;
  }
  optimizePollFailures = 0;
  const prog = $("optimize-progress");
  if (st.state === "running") {
    _showRunningControls(true);
    const tail = st.stopping ? ", stopping…" : "…";
    if (prog) prog.textContent = optimizeProgressLine(st) + tail;
    _schedulePoll(3000);
    return;
  }
  clearTimeout(optimizePollTimer); optimizePollTimer = null;
  _showRunningControls(false);
  if (st.state === "failed") {
    if (prog) prog.textContent = "Optimization failed: " + (st.error || "unknown error");
    return;
  }
  if (st.state === "done") {
    const how = st.cancelled ? "stopped early" : "done";
    if (prog) prog.textContent = `${how}: ${st.evals} plans tried in ${st.elapsed_s}s`;
    renderOptimizeResult(st);
  }
}

function renderOptimizeResult(st) {
  const box = $("optimize-result");
  if (!box) return;
  // A preponed-date search from Add New Orders shares this same search slot and
  // this same status endpoint (2026-09-08), but never this panel and never the
  // ordinary Apply button — that button applies unconditionally, with no idea a
  // "quote" search even exists, so it must never be handed one to look at.
  if (st.kind && st.kind !== "plan") {
    box.classList.add("hidden");
    box.innerHTML = "";
    return;
  }
  if (st.auto) {
    // An auto-triggered contest already applied itself (or found nothing better) —
    // never show a stale Apply/Discard panel for a decision that's already made.
    box.classList.remove("hidden");
    box.innerHTML = "<p>Auto-optimize finished. The plan updated itself if a better one was found.</p>";
    runPlan(false);
    return;
  }
  box.classList.remove("hidden");
  const rows = [
    ["Total days to finish", st.baseline ? st.baseline.makespan_days : "-",
     st.best ? st.best.makespan_days : "-"],
    ["Late orders", st.baseline ? `${st.baseline.late_orders} / ${st.baseline.orders}` : "-",
     st.best ? `${st.best.late_orders} / ${st.best.orders}` : "-"],
    ["Total days late, added up across all orders", st.baseline ? st.baseline.total_late_days : "-",
     st.best ? st.best.total_late_days : "-"],
    ["The single most late order (days)", st.baseline ? st.baseline.max_late_days : "-",
     st.best ? st.best.max_late_days : "-"],
  ];
  // Lateness distribution — what actually matters (how MANY orders, and how far late),
  // not just the raw count. A good plan reads as good here even if "late orders" looks high.
  const band = (label, key) => [label,
    st.baseline && st.baseline.bands ? st.baseline.bands[key] : "-",
    st.best && st.best.bands ? st.best.bands[key] : "-"];
  if (st.best && st.best.bands) {
    rows.push(
      band("• On-time orders", "on_time"),
      band("• Late 1–4 days (fine)", "d1_4"),
      band("• Late 5–9 days", "d5_9"),
      band("• Late 10–19 days", "d10_19"),
      band("• Late 20+ days (very bad)", "d20_plus"),
    );
  }
  const stoppedNote = st.cancelled ? " (stopped early: this is the best of the plans tried so far)" : "";
  let h = st.improved
    ? `<p><strong>A better job order was found${stoppedNote}.</strong> Press Apply below to start using it. Nothing changes until you press Apply.</p>`
    : `<p><strong>No better job order found.</strong> Your current plan is already the best one tried.</p>`;
  // Settings sweep: Optimize also tuned the mode's setting (overlap % under the
  // classic scheduler, transfer chunks under the flow scheduler).
  if (st.best_overlap != null && st.current_overlap != null) {
    const isChunks = st.knob === "flow_chunks";
    const name = isChunks ? "Batch flow (chunks)" : "Overlap";
    const unit = isChunks ? "" : "%";
    const nameLabel = isChunks ? name : `${name} (how early the next step can start)`;
    h += st.best_overlap !== st.current_overlap
      ? `<p>Best setting found: <strong>${nameLabel} ${st.best_overlap}${unit}</strong> (currently ${st.current_overlap}${unit}). Applying this plan also updates it automatically.</p>`
      : `<p>Your ${nameLabel} setting (${st.current_overlap}${unit}) was also tested against the alternatives. It is already the best.</p>`;
  }
  h += '<div class="table-wrap"><table><thead><tr><th></th><th>Now</th><th>After Apply</th></tr></thead><tbody>';
  rows.forEach((r) => {
    h += `<tr><td>${escapeHtml(String(r[0]))}</td><td>${escapeHtml(String(r[1]))}</td><td><strong>${escapeHtml(String(r[2]))}</strong></td></tr>`;
  });
  h += "</tbody></table></div>";
  // The "After Apply" numbers come from the plan the floor would get. If they could
  // not be worked out, the search's own numbers are shown, and the screen says so.
  if (st.metrics_error) {
    h += "<p>Could not work out the numbers for the plan you would get after Apply; these are the search's own numbers.</p>"
      + `<p class="muted">Reason: ${escapeHtml(String(st.metrics_error))}</p>`;
  }
  // Which delivery dates change if this plan is applied. null means the server could
  // not work it out; an empty list means nothing moves. Say each one differently.
  if (st.date_changes === null) {
    h += "<p>Could not work out which delivery dates change.</p>";
    if (st.date_changes_error) h += `<p class="muted">Reason: ${escapeHtml(String(st.date_changes_error))}</p>`;
  } else {
    const dc = st.date_changes || [];
    if (st.improved || dc.length) {
      const earlier = dc.filter((r) => r.days < 0).length;
      const later = dc.filter((r) => r.days > 0).length;
      h += dc.length
        ? `<p><strong>If you apply this plan, ${dc.length} delivery date${dc.length === 1 ? "" : "s"} change: ${earlier} earlier, ${later} later.</strong></p>`
          + '<div class="table-wrap"><table><thead><tr><th>SO</th><th>Item</th><th>Now</th><th>After</th><th>Change</th></tr></thead><tbody>'
          + dc.map((r) => `<tr><td>${escapeHtml(r.so)}</td><td>${escapeHtml(r.item)}</td><td>${isoToDdmmyyyy(r.now)}</td><td>${isoToDdmmyyyy(r.after)}</td><td>${r.days < 0 ? Math.abs(r.days) + " days earlier" : r.days + " days later"}</td></tr>`).join("")
          + "</tbody></table></div>"
        : "<p>No delivery date changes.</p>";
    }
  }
  // The orders that are physically impossible for the current crew (20+ days late) — the
  // ones to outsource, add a shift for, or renegotiate. The engine surfaces them instead
  // of silently juggling them; no software setting can make them on-time.
  const worst = (st.best && st.best.worst_orders) || [];
  if (worst.length) {
    h += `<div class="optimize-impossible"><p><strong>${worst.length} order${worst.length === 1 ? " is" : "s are"} 20+ days late, no matter how the jobs are ordered.</strong> There is not enough crew capacity for this much work. You will need to send work outside, add a shift, or ask the customer for a new date:</p><ul>`;
    worst.forEach((w) => {
      h += `<li>${escapeHtml(String(w.so))}-${escapeHtml(String(w.item))}: <strong>${w.days} days late</strong></li>`;
    });
    h += "</ul></div>";
  }
  // Apply / Discard are built here rather than in index.html, so the CSS
  // .admin-only rule can never reach them — the role gate has to be in JS
  // (2026-08-09 role-parity fix). The user role sees the SAME result table above
  // and is simply told whose decision it is; the server 403s both endpoints too.
  if (currentRole === "admin") {
    h += `<div class="optimize-actions">
            <button id="optimize-apply-btn" class="primary">Apply this job order</button>
            <button id="optimize-discard-btn" class="ghost-btn">Discard</button>
          </div>`;
  } else {
    h += `<p class="muted">Your admin decides whether to use this job order.</p>`;
  }
  box.innerHTML = h;
  if (currentRole !== "admin") return;   // nothing below to wire for the user role
  $("optimize-apply-btn").onclick = async () => {
    const applyBtn = $("optimize-apply-btn");
    const discardBtn = $("optimize-discard-btn");
    // Immediate feedback: apply + the follow-up re-plan take a few seconds, so make the
    // click obviously registered (disable both, show "Applying…") — matches Save/Stop.
    const _label = applyBtn.textContent;
    applyBtn.disabled = true;
    if (discardBtn) discardBtn.disabled = true;
    applyBtn.textContent = "Applying…";
    setStatus("Applying this plan…");
    try {
      const res = await fetch("/optimize/apply", { method: "POST" });
      if (!res.ok) {
        setStatus("Apply failed: " + (await res.text()), true);
        applyBtn.disabled = false; applyBtn.textContent = _label;
        if (discardBtn) discardBtn.disabled = false;
        return;
      }
      box.classList.add("hidden"); box.innerHTML = "";
      setStatus("✓ Applied. Rebuilding your plan…");
      await runPlan(false);
    } catch (e) {
      setStatus("Apply error: " + e.message, true);
      applyBtn.disabled = false; applyBtn.textContent = _label;
      if (discardBtn) discardBtn.disabled = false;
    }
  };
  $("optimize-discard-btn").onclick = () => { box.classList.add("hidden"); box.innerHTML = ""; };
}

const _sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// "Done entering — update plan": re-time the plan from today's punches. Jobs keep
// their machines; the server never starts a search from here.

async function doneOptimize() {
  if (!window.confirm(
    "Have you finished entering ALL of today's production updates?\n\n" +
    "This updates the times in the plan from what was entered. " +
    "Jobs keep their machines; only times change. " +
    "If you still have more to enter, click Cancel and finish first."
  )) return;
  const st = $("optimize-done-status");
  const doneBtn = $("optimize-done");
  if (doneBtn) doneBtn.disabled = true;
  lastDoneStatus = "";
  if (st) st.textContent = "Updating the plan…";
  try {
    const res = await fetch("/optimize/done", { method: "POST" });
    if (!res.ok) {
      lastDoneStatus = "Could not update the plan: " + (await res.text());
      if (st) st.textContent = lastDoneStatus;
      return;
    }
    await runPlan(false);
    lastDoneStatus = "Plan updated. Jobs keep their machines; only times changed.";
    const st2 = $("optimize-done-status");   // re-rendered by runPlan: query again
    if (st2) st2.textContent = lastDoneStatus;
  } catch (e) {
    lastDoneStatus = "Could not update the plan: " + e.message;
    const st3 = $("optimize-done-status");
    if (st3) st3.textContent = lastDoneStatus;
  } finally {
    const btn = $("optimize-done");   // may have been re-rendered by runPlan
    if (btn) btn.disabled = false;
    if (doneBtn) doneBtn.disabled = false;
  }
}

async function startOptimize() {
  if (!window.confirm(
    "Optimize may move jobs to different machines and change their order and delivery " +
    "dates. The floor will see a new plan once you press Apply. Continue?"
  )) return;
  const budget = "deep";   // one option (owner decision): ~1,800 plans in the cloud (~200 local)
  const prog = $("optimize-progress");
  const box = $("optimize-result");
  if (box) { box.classList.add("hidden"); box.innerHTML = ""; }
  _showRunningControls(true);
  if (prog) prog.textContent = "starting…";
  try {
    const res = await fetch("/optimize", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ budget }),
    });
    if (!res.ok) {
      if (prog) prog.textContent = "Could not start: " + (await res.text());
      _showRunningControls(false);
      return;
    }
    pollOptimizeStatus();
  } catch (e) {
    if (prog) prog.textContent = "Request failed: " + e.message;
    _showRunningControls(false);
  }
}

async function stopOptimize() {
  const stopBtn = $("optimize-stop");
  if (stopBtn) stopBtn.disabled = true;
  try {
    await fetch("/optimize/cancel", { method: "POST" });   // keeps best-so-far
  } catch (e) { /* the poll will still pick up the done state */ }
  if (stopBtn) stopBtn.disabled = false;
  pollOptimizeStatus();   // reflect "stopping…" / result promptly
}

// ---- Add New Orders (2026-09-08 spec) ----
// Admin only, end to end: the nav link is .admin-only CSS-hidden and showView()
// bounces a non-admin off the hash, but neither of those reaches markup this
// file builds at runtime, so every function below checks the role itself too
// (2026-08-09 lesson — CSS cannot reach JS-built markup).
function newOrdersAllowed() {
  return currentRole === "admin";
}

// Turn a failed response into plain English instead of the raw JSON body
// (2026-09-09 fix: a role change mid-session once showed
// `Could not load new orders: {"detail":"admin only"}` on screen — a director
// should never see that). `body` is the already-parsed JSON, or null when the
// response was not JSON at all; `fallback` is shown when there is no usable
// `detail` and the status is not a role error.
function friendlyDetail(body, res, fallback) {
  const detail = body && typeof body.detail === "string" ? body.detail.trim() : "";
  if (detail) return detail;
  if (res && (res.status === 401 || res.status === 403)) {
    return "This is for admins only. Reload the page and sign in as an admin.";
  }
  return fallback || "Something went wrong. Reload the page and try again.";
}
// Plain-English message for a fetch() that never reached the server at all
// (a dropped connection, a spun-down instance) rather than the raw browser
// exception text.
function friendlyNetworkError() {
  return "Could not reach the server. Check your connection and try again.";
}

function renderNewOrders() {
  if (!newOrdersAllowed()) return;
  loadNewOrders();
}

async function loadNewOrders() {
  if (!newOrdersAllowed()) return;
  try {
    const res = await fetch("/new-orders/drafts");
    if (!res.ok) {
      const body = await res.json().catch(() => null);
      setStatus("Could not load new orders: "
        + friendlyDetail(body, res, "Reload the page and try again."), true);
      return;
    }
    const body = await res.json();
    noItems = body.items || [];
    noSoPrefix = body.so_prefix || "";
    noLines = (body.drafts || []).map((d) => (
      { so_no: d.so_no, item_code: d.item_code, qty: d.qty, error: "" }));
    renderNewOrderLines();
  } catch (e) {
    setStatus("Could not load new orders: " + friendlyNetworkError(), true);
  }
}

function renderNewOrderLines() {
  const list = $("no-items-list");
  if (list) {
    list.innerHTML = noItems.map((it) =>
      `<option value="${escapeHtml(it.item_code)}">${escapeHtml(it.item_code)} - ${escapeHtml(it.item_name)}</option>`
    ).join("");
  }
  const tbody = $("no-lines");
  if (!tbody) return;
  if (!noLines.length) {
    tbody.innerHTML = '<tr><td colspan="4" class="empty">No lines yet. Press "Add another line" to start.</td></tr>';
    return;
  }
  let h = "";
  noLines.forEach((l, i) => {
    h += `<tr>
      <td><input type="text" class="no-input no-so" data-i="${i}" value="${escapeHtml(l.so_no || "")}" placeholder="SO number" /></td>
      <td><input type="text" class="no-input no-item" list="no-items-list" data-i="${i}" value="${escapeHtml(l.item_code || "")}" placeholder="Type to search an item" /></td>
      <td><input type="number" min="1" step="1" class="no-input no-qty" data-i="${i}" value="${l.qty || ""}" placeholder="Qty" /></td>
      <td><button type="button" class="ghost-btn small no-remove" data-i="${i}">✕</button></td>
    </tr>`;
    if (l.error) {
      h += `<tr class="no-error-row"><td colspan="4" class="warn">${escapeHtml(l.error)}</td></tr>`;
    }
  });
  tbody.innerHTML = h;
  tbody.querySelectorAll(".no-so, .no-item, .no-qty").forEach((el) => {
    el.onchange = () => onNoLineChanged(Number(el.dataset.i));
  });
  tbody.querySelectorAll(".no-remove").forEach((el) => {
    el.onclick = () => removeNewOrderLine(Number(el.dataset.i));
  });
}

function onNoLineChanged(i) {
  if (!newOrdersAllowed() || !noLines[i]) return;
  const so = document.querySelector(`.no-so[data-i="${i}"]`);
  const item = document.querySelector(`.no-item[data-i="${i}"]`);
  const qty = document.querySelector(`.no-qty[data-i="${i}"]`);
  noLines[i].so_no = so ? so.value : noLines[i].so_no;
  noLines[i].item_code = item ? item.value : noLines[i].item_code;
  noLines[i].qty = qty ? qty.value : noLines[i].qty;
  saveNewOrderDrafts(i);
}

function addNewOrderLine() {
  if (!newOrdersAllowed()) return;
  noLines.push({ so_no: noSoPrefix, item_code: "", qty: "", error: "" });
  renderNewOrderLines();
}

function removeNewOrderLine(i) {
  if (!newOrdersAllowed()) return;
  noLines.splice(i, 1);
  renderNewOrderLines();
  saveNewOrderDrafts();
}

// Save the whole draft list on every edit — the same shape the server would
// accept for real, so a line is never accepted here and refused later (see the
// task brief). A rejection is shown against the row that was just edited and
// keeps what he typed; nothing is cleared.
async function saveNewOrderDrafts(editedIndex) {
  if (!newOrdersAllowed()) return;
  const payload = {
    drafts: noLines.map((l) => ({
      so_no: l.so_no || "", item_code: l.item_code || "", qty: Number(l.qty) || 0 })),
  };
  try {
    const res = await fetch("/new-orders/drafts", {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (res.status === 400) {
      const body = await res.json().catch(() => null);
      noLines.forEach((l) => { l.error = ""; });
      if (editedIndex !== undefined && noLines[editedIndex]) {
        noLines[editedIndex].error = friendlyDetail(body, res, "This line could not be saved.");
      }
      renderNewOrderLines();
      return;
    }
    if (!res.ok) {
      const body = await res.json().catch(() => null);
      setStatus("Could not save: " + friendlyDetail(body, res, "Reload the page and try again."), true);
      return;
    }
    noLines.forEach((l) => { l.error = ""; });
    renderNewOrderLines();
  } catch (e) {
    setStatus("Could not save: " + friendlyNetworkError(), true);
  }
}

async function quoteNewOrders() {
  if (!newOrdersAllowed()) return;
  const btn = $("no-quote-btn");
  const label = btn ? btn.textContent : null;
  if (btn) { btn.disabled = true; btn.textContent = "Optimizing…"; }
  const result = $("no-result");
  if (result) result.innerHTML = "";
  const prepone = $("no-prepone");
  if (prepone) { prepone.classList.add("hidden"); prepone.innerHTML = ""; }
  closeLaterPanel();
  try {
    const res = await fetch("/new-orders/quote", { method: "POST" });
    const body = await res.json().catch(() => null);
    if (!res.ok) {
      if (result) result.innerHTML =
        `<p class="warn">${escapeHtml(friendlyDetail(body, res, "Could not quote these orders."))}</p>`;
      return;
    }
    noQuote = body;
    renderQuote(body);
  } catch (e) {
    if (result) result.innerHTML = `<p class="warn">${escapeHtml(friendlyNetworkError())}</p>`;
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = label; }
  }
}

// The refusal path is not decoration — it is the promise the whole feature
// makes: if the quote could not be confirmed against the plan in force, no
// date is shown, full stop.
function renderQuote(body) {
  const el = $("no-result");
  if (!el) return;
  if (!body.verified) {
    const reason = body.reason || "the quote could not be confirmed against the plan in force";
    el.innerHTML = '<p class="warn">This quote could not be confirmed: '
      + escapeHtml(reason) + '. No date is shown. '
      + 'Press Finish and Optimize again.</p>';
    return;
  }
  const rows = body.lines.map((l) => {
    if (!l.completion) {
      return `<tr><td>${escapeHtml(l.so_no)}</td><td>${escapeHtml(l.item_code)}</td>`
        + `<td colspan="2" class="warn">${escapeHtml(l.error || "Could not be scheduled.")}</td></tr>`;
    }
    return `<tr><td>${escapeHtml(l.so_no)}</td>`
      + `<td>${escapeHtml(l.item_code)} ${escapeHtml(l.item_name || "")}</td>`
      + `<td>${escapeHtml(String(l.qty))}</td>`
      + `<td><strong>${isoToDdmmyyyy(l.completion)}</strong></td></tr>`;
  }).join("");
  el.innerHTML = '<div class="table-wrap"><table><thead><tr>'
    + '<th>SO number</th><th>Item</th><th>Qty</th><th>Finishes</th></tr></thead><tbody>'
    + rows + '</tbody></table></div>'
    + `<p class="ok">All ${body.existing_count} existing orders keep the completion date they have today.</p>`
    + '<div class="cfg-row">'
    + '<button id="no-add-btn" class="primary" type="button">Add these orders</button>'
    + '<button id="no-earlier-btn" class="ghost-btn" type="button">I need one earlier</button>'
    + '<button id="no-later-btn" class="ghost-btn" type="button">Customer wants it later</button>'
    + '<button id="no-discard-btn" class="ghost-btn" type="button">Discard</button>'
    + '</div>';
  quoteStamp = body.stamp;
  const addBtn = $("no-add-btn");
  if (addBtn) addBtn.onclick = addNewOrders;
  const earlierBtn = $("no-earlier-btn");
  if (earlierBtn) earlierBtn.onclick = showPreponePanel;
  const laterBtn = $("no-later-btn");
  if (laterBtn) laterBtn.onclick = showLaterPanel;
  const discardBtn = $("no-discard-btn");
  if (discardBtn) discardBtn.onclick = discardQuote;
}

// Discard means discard: the typed lines are cleared server-side too (PUT an
// empty draft list), not just the quote on screen — otherwise a director who
// presses Discard finds the same line waiting for him tomorrow (2026-09-09
// fix). Nothing is in the book yet and re-typing a line is cheap, so this
// does not confirm first.
async function discardQuote() {
  if (!newOrdersAllowed()) return;
  const el = $("no-result");
  quoteStamp = null; noQuote = null;
  closeLaterPanel();
  try {
    const res = await fetch("/new-orders/drafts", {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ drafts: [] }),
    });
    if (!res.ok) {
      const body = await res.json().catch(() => null);
      setStatus("Could not discard: " + friendlyDetail(body, res, "Reload the page and try again."), true);
      return;
    }
  } catch (e) {
    setStatus("Could not discard: " + friendlyNetworkError(), true);
    return;
  }
  if (el) el.innerHTML = "";
  noLines = [];
  renderNewOrderLines();
}

// The stale quote is a normal outcome, not an error to swallow: the plan moved
// since the quote was taken, so the date it promised may no longer be true. The
// fix is simply to press Finish and Optimize again — Finish and Optimize itself
// is untouched and stays ready.
async function addNewOrders() {
  if (!newOrdersAllowed()) return;
  const btn = $("no-add-btn");
  if (btn) { btn.disabled = true; btn.textContent = "Adding…"; }
  try {
    const res = await fetch("/new-orders/add", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ stamp: quoteStamp }),
    });
    if (res.status === 409) {
      const body = await res.json().catch(() => null);
      $("no-result").innerHTML = `<p class="warn">${escapeHtml(
        friendlyDetail(body, res, "The plan has changed since this quote. Press Finish and Optimize again."))}</p>`;
      return;
    }
    if (!res.ok) {
      const body = await res.json().catch(() => null);
      setStatus("Could not add these orders: "
        + friendlyDetail(body, res, "Reload the page and try again."), true);
      return;
    }
    const body = await res.json();
    $("no-result").innerHTML = `<p class="ok">${body.added} order(s) added to the plan.</p>`;
    noQuote = null; quoteStamp = null;
    closeLaterPanel();
    await loadNewOrders();
    await runPlan(false);
  } catch (e) {
    setStatus("Could not add these orders: " + friendlyNetworkError(), true);
  }
}

// "Customer wants it later": the opposite of the earlier button. A date box per
// line (pre-filled with the quoted completion), a preview that shows when each
// line would start and finish, and an Add that uses the same quote stamp.
function closeLaterPanel() {
  laterPreviewed = null;
  const p = $("no-later");
  if (p) { p.classList.add("hidden"); p.innerHTML = ""; }
}

function showLaterPanel() {
  if (!newOrdersAllowed() || !noQuote) return;
  const el = $("no-later");
  if (!el) return;
  const earlier = $("no-prepone");
  if (earlier) { earlier.classList.add("hidden"); earlier.innerHTML = ""; }
  el.classList.remove("hidden");
  const rows = noQuote.lines.filter((l) => l.completion).map((l) => {
    const key = l.so_no + "\x1f" + l.item_code;
    return `<tr><td>${escapeHtml(l.so_no)}</td>`
      + `<td>${escapeHtml(l.item_code)} ${escapeHtml(l.item_name || "")}</td>`
      + `<td>${escapeHtml(isoToDdmmyyyy(l.completion))}</td>`
      + `<td><input type="date" class="no-input no-later-date" data-key="${escapeHtml(key)}" data-quoted="${escapeHtml(l.completion)}" value="${escapeHtml(l.completion)}" /></td></tr>`;
  }).join("");
  el.innerHTML = '<h3>Customer wants it later</h3>'
    + '<p class="explainer">Pick the delivery date the customer wants for each line. '
    + 'The order is held and started as late as it can be, so it finishes 4 days before that date.</p>'
    + '<div class="table-wrap"><table><thead><tr><th>SO number</th><th>Item</th><th>Quoted finish</th><th>Delivery date</th></tr></thead><tbody>'
    + rows + '</tbody></table></div>'
    + '<div class="cfg-row">'
    + '<button id="no-later-preview" class="primary" type="button">Show the plan</button>'
    + '<button id="no-later-cancel" class="ghost-btn" type="button">Cancel</button>'
    + '</div>'
    + '<div id="no-later-progress" class="status"></div>'
    + '<div id="no-later-result"></div>';
  laterPreviewed = null;
  document.querySelectorAll(".no-later-date").forEach((inp) => {
    inp.onchange = inp.oninput = () => {
      laterPreviewed = null;
      const r = $("no-later-result");
      if (r) r.innerHTML = "";
    };
  });
  const prev = $("no-later-preview");
  if (prev) prev.onclick = previewLater;
  const cancel = $("no-later-cancel");
  if (cancel) cancel.onclick = () => { el.classList.add("hidden"); el.innerHTML = ""; };
}

// {"<so>\x1f<item>": "YYYY-MM-DD"} for the lines whose date is LATER than that
// line's quoted finish, or null (with a message on the panel). A line left at its
// quoted date is not "wanted later": it is re-planned with the others held back and
// its new finish becomes its delivery date (spec 6.3), so it is not sent. The
// server applies the same rule; this only saves the round trip.
function collectLaterDates() {
  const dates = {};
  let blank = false, earlier = false;
  document.querySelectorAll(".no-later-date").forEach((inp) => {
    if (!inp.value) { blank = true; return; }
    const quoted = inp.dataset.quoted || "";
    if (quoted && inp.value < quoted) earlier = true;
    else if (!quoted || inp.value > quoted) dates[inp.dataset.key] = inp.value;
  });
  const pg = $("no-later-progress");
  if (blank) {
    if (pg) pg.textContent = "Pick a date for every line.";
    return null;
  }
  if (earlier) {
    if (pg) pg.textContent = 'A date before the quoted finish: use "I need one earlier".';
    return null;
  }
  if (!Object.keys(dates).length) {
    if (pg) pg.textContent = "Pick a later date for at least one line.";
    return null;
  }
  return dates;
}

// Sends exactly ``dates`` (the caller captured them BEFORE the request, so a box
// edited while the request is in flight can never be stored as "previewed").
async function postLater(add, dates) {
  if (add && !dates) {
    const pg0 = $("no-later-progress");
    if (pg0) pg0.textContent = "Press Show the plan again before adding.";
    return null;
  }
  if (!dates) return null;
  const pg = $("no-later-progress");
  if (pg) pg.textContent = add ? "Adding…" : "Working out the plan…";
  try {
    const res = await fetch("/new-orders/later", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ stamp: quoteStamp, dates: dates, add: add }),
    });
    const body = await res.json().catch(() => null);
    if (res.status === 409) {
      if (pg) pg.textContent = friendlyDetail(body, res,
        "The plan has changed since this quote. Press Finish and Optimize again.");
      return null;
    }
    if (!res.ok) {
      if (pg) pg.textContent = friendlyDetail(body, res, "Could not work out this plan.");
      return null;
    }
    if (pg) pg.textContent = "";
    return body;
  } catch (e) {
    if (pg) pg.textContent = friendlyNetworkError();
    return null;
  }
}

async function previewLater() {
  if (!newOrdersAllowed()) return;
  laterPreviewed = null;
  const old = $("no-later-result");
  if (old) old.innerHTML = "";
  // Captured BEFORE the await: what is sent is what is stored as previewed.
  const dates = collectLaterDates();
  if (!dates) return;
  const btn = $("no-later-preview");
  if (btn) btn.disabled = true;
  try {
    const body = await postLater(false, dates);
    if (body) {
      laterPreviewed = dates;
      renderLaterResult(body);
    }
  } finally {
    const b = $("no-later-preview");
    if (b) b.disabled = false;
  }
}

function renderLaterResult(body) {
  const el = $("no-later-result");
  if (!el) return;
  const rows = (body.lines || []).map((l) => {
    const start = l.start_from ? isoToDdmmyyyy(l.start_from) : "Now";
    const bad = l.meets === false;
    const note = bad
      ? `<br><span class="warn">Cannot finish 4 days before this date; earliest finish ${escapeHtml(isoToDdmmyyyy(l.completion))}</span>`
      : "";
    return `<tr class="${bad ? "warn" : ""}"><td>${escapeHtml(l.so_no)}</td>`
      + `<td>${escapeHtml(l.item_code)} ${escapeHtml(l.item_name || "")}</td>`
      + `<td>${escapeHtml(String(l.qty))}</td>`
      + `<td>${escapeHtml(start)}</td>`
      + `<td><strong>${escapeHtml(isoToDdmmyyyy(l.completion))}</strong></td>`
      + `<td>${escapeHtml(isoToDdmmyyyy(l.delivery_date))}${note}</td></tr>`;
  }).join("");
  el.innerHTML = '<div class="table-wrap"><table><thead><tr>'
    + '<th>SO number</th><th>Item</th><th>Qty</th><th>Starts from</th><th>Finishes</th><th>Delivery</th>'
    + '</tr></thead><tbody>' + rows + '</tbody></table></div>'
    + `<p class="ok">All ${escapeHtml(String(body.existing_count))} existing orders keep the completion date they have today.</p>`
    + '<div class="cfg-row">'
    + '<button id="no-later-add" class="primary" type="button">Add these orders</button>'
    + '<button id="no-later-cancel-result" class="ghost-btn" type="button">Cancel</button>'
    + '</div>';
  const addBtn = $("no-later-add");
  if (addBtn) addBtn.onclick = addLater;
  const cancel = $("no-later-cancel-result");
  if (cancel) cancel.onclick = () => { el.innerHTML = ""; };
}

async function addLater() {
  if (!newOrdersAllowed()) return;
  const btn = $("no-later-add");
  if (btn) btn.disabled = true;
  const body = await postLater(true, laterPreviewed);
  if (!body) { if (btn) btn.disabled = false; return; }
  closeLaterPanel();
  const warn = body.warning ? ` <span class="warn">${escapeHtml(body.warning)}</span>` : "";
  $("no-result").innerHTML = `<p class="ok">${escapeHtml(String(body.added))} order(s) added to the plan.</p>${warn}`;
  noQuote = null; quoteStamp = null;
  await loadNewOrders();
  await runPlan(false);
}

// A date box per line, pre-filled with its quoted completion (or the date
// already typed on an earlier pass), and the confirmation warning this can
// never skip.
function showPreponePanel() {
  if (!newOrdersAllowed() || !noQuote) return;
  const el = $("no-prepone");
  if (!el) return;
  closeLaterPanel();
  el.classList.remove("hidden");
  const rows = noQuote.lines.map((l) => {
    const key = l.so_no + "\x1f" + l.item_code;
    const val = l.completion || l.target_date || "";
    return `<tr><td>${escapeHtml(l.so_no)}</td>`
      + `<td>${escapeHtml(l.item_code)} ${escapeHtml(l.item_name || "")}</td>`
      + `<td><input type="date" class="no-input no-target-date" data-key="${escapeHtml(key)}" value="${escapeHtml(val)}" /></td></tr>`;
  }).join("");
  el.innerHTML = '<h3>Ask for an earlier date</h3>'
    + '<p class="explainer">Pick the date you need for each line, then start the search.</p>'
    + '<div class="table-wrap"><table><thead><tr><th>SO number</th><th>Item</th><th>Needed by</th></tr></thead><tbody>'
    + rows + '</tbody></table></div>'
    + '<div class="cfg-row">'
    + '<button id="no-prepone-search" class="primary" type="button">Search a preponed date</button>'
    + '<button id="no-prepone-cancel" class="ghost-btn" type="button">Cancel</button>'
    + '</div>'
    + '<div id="no-prepone-progress" class="status"></div>'
    + '<div id="no-prepone-result"></div>';
  const searchBtn = $("no-prepone-search");
  if (searchBtn) searchBtn.onclick = startPrepone;
  const cancelBtn = $("no-prepone-cancel");
  if (cancelBtn) cancelBtn.onclick = () => { el.classList.add("hidden"); el.innerHTML = ""; };
}

async function startPrepone() {
  if (!newOrdersAllowed()) return;
  // A date AFTER the quoted one is the other button's job. Say so here, before
  // the confirmation and before any search starts.
  const quoted = {};
  ((noQuote && noQuote.lines) || []).forEach((l) => {
    if (l.completion) quoted[l.so_no + "\x1f" + l.item_code] = l.completion;
  });
  const tooLate = Array.from(document.querySelectorAll(".no-target-date")).some(
    (inp) => inp.value && quoted[inp.dataset.key] && inp.value > quoted[inp.dataset.key]);
  if (tooLate) {
    const pg = $("no-prepone-progress");
    if (pg) pg.textContent = 'Use "Customer wants it later" for a date after the quoted one.';
    return;
  }
  // This can never be a silent click: it drops the protection that keeps
  // every existing order in place, and takes 10 to 30 minutes.
  if (!window.confirm(
    "This drops the protection that keeps your existing orders in place.\n\n" +
    "Existing orders can move earlier or later. The search takes 10 to 30 minutes.\n\n" +
    "Continue?")) return;
  const targets = {};
  document.querySelectorAll(".no-target-date").forEach((inp) => {
    if (inp.value) targets[inp.dataset.key] = inp.value;
  });
  const searchBtn = $("no-prepone-search");
  if (searchBtn) searchBtn.disabled = true;
  const prog = $("no-prepone-progress");
  if (prog) prog.textContent = "starting…";
  try {
    const res = await fetch("/new-orders/prepone", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ targets }),
    });
    const body = await res.json().catch(() => null);
    if (!res.ok) {
      if (prog) prog.textContent = friendlyDetail(body, res, "Could not start the search.");
      if (searchBtn) searchBtn.disabled = false;
      return;
    }
    await pollPreponeStatus();
  } catch (e) {
    if (prog) prog.textContent = friendlyNetworkError();
    if (searchBtn) searchBtn.disabled = false;
  }
}

// Reuses the same GET /optimize/status the Settings deep search polls and the
// same progress-line text (optimizeProgressLine) — one search slot, one status
// endpoint, two different places that watch it. This one never touches
// #optimize-progress / #optimize-result (the Settings panel), and
// renderOptimizeResult() is guarded the other way (it ignores a "quote" kind)
// so the two can never cross wires.
async function pollPreponeStatus() {
  const prog = $("no-prepone-progress");
  for (;;) {
    let st;
    try {
      const r = await fetch("/optimize/status");
      if (!r.ok) { await _sleep(3000); continue; }
      st = await r.json();
    } catch (e) { await _sleep(3000); continue; }
    if (st.state === "running") {
      if (prog) prog.textContent = "Searching… " + optimizeProgressLine(st) + " (10 to 30 minutes)";
      await _sleep(3000);
      continue;
    }
    const searchBtn = $("no-prepone-search");
    if (searchBtn) searchBtn.disabled = false;
    if (st.state === "failed") {
      if (prog) prog.textContent = "The search could not finish: " + (st.error || "unknown error");
      return;
    }
    if (st.state === "done" && st.kind === "quote") {
      if (prog) prog.textContent = st.cancelled
        ? "Stopped early. Showing the best plan found so far."
        : "Search finished.";
      await renderPreponeResult(st);
      return;
    }
    if (prog) prog.textContent = "The search did not finish as expected. Try again.";
    return;
  }
}

// Whole days from ISO date `a` to ISO date `b` (b - a), or null if either is
// unparsable. Used to say "3 days later than asked" in plain words.
function isoDaysDiff(a, b) {
  const da = isoToDate(a), db = isoToDate(b);
  if (!da || !db) return null;
  return Math.round((db - da) / 86400000);
}

// What was achieved per line, and every existing order that moved (worst
// first), with the totals — then Accept or Cancel. Cancel changes nothing.
//
// Deliberately does NOT read `noQuote` or the on-screen `.no-target-date`
// inputs for the "New orders" table — both are null/gone the moment the page
// is reloaded, which is the NORMAL way to view this result (the search takes
// 10 to 30 minutes and the instance can spin down in the meantime). Before
// this fix the table rendered with zero rows on reload, showing every
// existing order that got worse and nothing about what the new orders
// achieved (2026-09-09 fix). "Asked" and the item name come fresh from
// GET /new-orders/drafts — the server-side draft rows, which persist across a
// reload and are only cleared on accept/discard. "Achieved" comes from the
// search result's own `expected` map, the one definition of "when this order
// finishes" every other surface already uses.
async function renderPreponeResult(st) {
  const el = $("no-prepone-result");
  if (!el) return;
  let drafts = [];
  try {
    const res = await fetch("/new-orders/drafts");
    if (res.ok) { const body = await res.json(); drafts = body.drafts || []; }
  } catch (e) { /* reported per row below via the empty-drafts message */ }
  const achieved = (st.best && st.best.expected) || {};
  const impossible = [];
  let h = "<h4>New orders</h4><div class=\"table-wrap\"><table><thead><tr>"
    + "<th>SO number</th><th>Item</th><th>Asked</th><th>Achieved</th></tr></thead><tbody>";
  if (!drafts.length) {
    h += '<tr><td colspan="4" class="warn">Could not load these lines. Reload the page.</td></tr>';
  }
  drafts.forEach((d) => {
    const key = d.so_no + "\x1f" + d.item_code;
    const asked = d.target_date;
    const got = achieved[key];
    let cell;
    if (!got) {
      cell = '<span class="warn">Could not work out a finish date for this line.</span>';
    } else if (!asked) {
      cell = `<strong>${isoToDdmmyyyy(got)}</strong>`;
    } else {
      const diff = isoDaysDiff(asked, got);
      if (diff === null) {
        cell = `<strong>${isoToDdmmyyyy(got)}</strong>`;
      } else if (diff <= 0) {
        cell = `<strong class="ok">${isoToDdmmyyyy(got)}</strong> · met the date asked for`;
      } else {
        // The search always meets the date when the shop can (2026-10-27): it is
        // weighed above every other order. Later than asked therefore means it
        // cannot be made at all. The asked date is still the one saved.
        cell = `<strong class="warn">${isoToDdmmyyyy(got)}</strong> · `
          + `${diff} day${diff === 1 ? "" : "s"} later than asked`;
        impossible.push(`${escapeHtml(d.so_no)}: the plan cannot finish this before `
          + `<strong>${isoToDdmmyyyy(got)}</strong>. ${isoToDdmmyyyy(asked)} is saved `
          + `as the delivery date, but the plan will be ${diff} day${diff === 1 ? "" : "s"} late.`);
      }
    }
    h += `<tr><td>${escapeHtml(d.so_no)}</td><td>${escapeHtml(d.item_code)} ${escapeHtml(d.item_name || "")}</td>`
      + `<td>${asked ? isoToDdmmyyyy(asked) : "-"}</td>`
      + `<td>${cell}</td></tr>`;
  });
  h += "</tbody></table></div>";
  if (impossible.length) {
    h += '<div class="no-impossible">' + impossible.map((t) => `<p>${t}</p>`).join("")
      + "<p>Even with this order put first on every machine, ahead of every existing "
      + "order, the machines and people it needs are not free enough to make that date.</p></div>";
  }
  const mv = st.quote_movement;
  const moved = (mv && mv.moved) || [];
  h += `<h4>Existing orders that moved: ${moved.length}</h4>`;
  if (moved.length) {
    h += "<div class=\"table-wrap\"><table><thead><tr>"
      + "<th>SO number</th><th>Item</th><th>Before</th><th>After</th><th></th></tr></thead><tbody>";
    moved.forEach((m) => {
      h += `<tr><td>${escapeHtml(m.so_no)}</td><td>${escapeHtml(m.item_code)}</td>`
        + `<td>${isoToDdmmyyyy(m.before)}</td><td>${isoToDdmmyyyy(m.after)}</td>`
        + `<td class="warn">${m.days} day${m.days === 1 ? "" : "s"} later</td></tr>`;
    });
    h += "</tbody></table></div>";
  } else {
    h += '<p class="ok">No existing order moved later.</p>';
  }
  // `quote_movement` is missing when the movement summary itself failed to
  // compute server-side — say so plainly rather than printing "null -> null".
  if (mv && mv.late_days_before !== null && mv.late_days_after !== null) {
    h += `<p>Total days late across the plan: ${mv.late_days_before} → <strong>${mv.late_days_after}</strong></p>`;
  } else {
    h += '<p class="warn">Total days late across the plan could not be worked out.</p>';
  }
  h += '<div class="cfg-row">'
    + '<button id="no-prepone-accept" class="primary" type="button">Accept this plan</button>'
    + '<button id="no-prepone-cancel-result" class="ghost-btn" type="button">Cancel</button>'
    + '</div>';
  el.innerHTML = h;
  const acceptBtn = $("no-prepone-accept");
  if (acceptBtn) acceptBtn.onclick = acceptPrepone;
  const cancelBtn = $("no-prepone-cancel-result");
  if (cancelBtn) cancelBtn.onclick = () => {
    const panel = $("no-prepone");
    if (panel) { panel.classList.add("hidden"); panel.innerHTML = ""; }
  };
}

async function acceptPrepone() {
  if (!newOrdersAllowed()) return;
  const btn = $("no-prepone-accept");
  const label = btn ? btn.textContent : null;
  if (btn) { btn.disabled = true; btn.textContent = "Adding…"; }
  try {
    const res = await fetch("/new-orders/prepone/accept", { method: "POST" });
    const body = await res.json().catch(() => null);
    if (!res.ok) {
      setStatus("Could not accept this plan: "
        + friendlyDetail(body, res, "Reload the page and try again."), true);
      return;
    }
    const panel = $("no-prepone");
    if (panel) { panel.classList.add("hidden"); panel.innerHTML = ""; }
    const result = $("no-result");
    if (result) result.innerHTML = `<p class="ok">${body.added} order(s) added, with this plan now in force.</p>`;
    noQuote = null; quoteStamp = null;
    closeLaterPanel();
    await loadNewOrders();
    await runPlan(false);
  } catch (e) {
    setStatus("Could not accept this plan: " + friendlyNetworkError(), true);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = label; }
  }
}

// ---- Loader report (collapsible) ----
const REPORT_LABELS = {
  PENDING_MASTER_DATA: "machines not yet in your Machine master (used anyway)",
  NO_ROUTING: "orders without routing",
  TIME_COERCION: "cycle times auto-converted to minutes",
  BAD_DELIVERY_DATE: "bad delivery dates", MISSING_SHEET: "missing sheets",
  BAD_QTY: "unreadable SO quantities", DUPLICATE_PROCESS: "repeated process names in a routing",
};
// The data-gaps card wraps BOTH warning panels and lives outside the admin-only
// "Add orders" card, so the user role sees warnings about its own data too
// (2026-08-09 role-parity fix). Show the card only while one of them has content,
// or every plan would render an empty box on the Orders tab.
function syncDataGapsCard() {
  const card = $("data-gaps-card");
  if (!card) return;
  const shown = ["fixed-plan-alerts", "report-panel", "report-noroute"]
    .some((id) => { const el = $(id); return el && !el.classList.contains("hidden"); });
  card.classList.toggle("hidden", !shown);
}

function renderFixedPlanAlerts(alerts) {
  const el = $("fixed-plan-alerts");
  if (!el) return;
  if (!alerts || !alerts.length) { el.classList.add("hidden"); el.innerHTML = ""; syncDataGapsCard(); return; }
  // The notices say "Press Optimize"; only the admin has that button (B5). The
  // container stays visible to both roles (role gating belongs on the control).
  // Only once /me has said "user": never while the role is still unknown.
  const lead = currentRole === "user"
    ? "<p>Your admin can press Optimize to fix this.</p>" : "";
  el.innerHTML = "<p><strong>Optimize recommended</strong></p>" + lead + "<ul>"
    + alerts.map((a) => `<li>${escapeHtml(a)}</li>`).join("") + "</ul>";
  el.classList.remove("hidden");
  syncDataGapsCard();
}

function renderReport(report) {
  const panel = $("report-panel"), toggle = $("report-toggle"), detail = $("report-detail");
  if (!report || !report.rows || report.rows.length === 0) {
    panel.classList.add("hidden"); syncDataGapsCard(); return;
  }
  panel.classList.remove("hidden");
  syncDataGapsCard();
  const counts = {};
  report.rows.forEach((r) => { counts[r[0]] = (counts[r[0]] || 0) + 1; });
  const parts = Object.entries(counts).map(([k, v]) => `${v} ${REPORT_LABELS[k] || k}`).join(", ");
  toggle.innerHTML = `⚠ ${parts} (data gaps): click to view <span class="chev">▸</span>`;
  detail.innerHTML = tableHtml(report, true);
  detail.classList.add("hidden"); toggle.classList.remove("open");
  toggle.onclick = () => { const open = !detail.classList.toggle("hidden"); toggle.classList.toggle("open", open); };
}

// ---- Per-view content (rule6 = Schedule, rule7 = Daily Entry) ----
// The fixed nav (renderView/showView) drives which view is visible; this renders
// the dynamic content for the rule-backed views into their per-view mount.
function renderTab(key) {
  if (key === "orders") { renderOrders(); return; }
  if (key === "gantt") { renderGantt(); return; }
  if (key === "analytics") { renderAnalytics(); return; }
  const entry = currentTrace ? currentTrace[key] : null;
  const meta = RULES[key];
  const root = mountFor(key);
  if (!entry) {
    root.innerHTML = planEverLoaded
      ? '<p class="placeholder">No plan yet. Add orders on the Add New Orders tab to get started.</p>'
      : '<p class="placeholder">Loading your plan…</p>';
    return;
  }

  // Machine schedule: don't fall through to an empty table shell — guide the
  // owner back to Orders, same pattern already used by Gantt/Analytics.
  if (key === "rule6" && (!entry.output || !entry.output.rows || !entry.output.rows.length)) {
    root.innerHTML = '<p class="placeholder">No schedule yet. Add orders on the Orders tab first.</p>';
    return;
  }

  const noActiveOrders = !currentOrders || !currentOrders.rows || !currentOrders.rows.length;

  // "Machine schedule" and "Daily entry" already carry a heading on their card
  // (index.html) — don't repeat it here with an internal "Rule N:" label.
  let html = (key === "rule6" || key === "rule7")
    ? ""
    : `<div class="rule-header"><h2>Rule ${meta.n}: ${meta.title}</h2></div>`;
  if (entry.reached === false) {
    html += '<div class="not-reached-box">This step didn’t run because an earlier step hit a '
      + 'problem. Check the warning above, fix the data, then Save &amp; re-plan.</div>';
    root.innerHTML = html; return;
  }
  if (entry.error) {
    html += `<div class="error-box"><strong>Planning stopped</strong> on order `
      + `<code>${escapeHtml(String(entry.error.record_id))}</code>: ${escapeHtml(entry.error.message)}. `
      + `Fix this order's data, then Save &amp; re-plan.</div>`;
  }
  if (key === "rule7") {
    html += noActiveOrders
      ? '<p class="placeholder">No orders to enter yet. Add orders on the '
        + '<strong>Add New Orders</strong> tab first, then come back here.</p>'
      : actualsFormHtml();
  }

  // Task 3: let operators download the machine schedule to print and follow.
  if (key === "rule6" && entry.output && entry.output.rows && entry.output.rows.length) {
    html += '<div class="dl-toolbar">'
      + '<button id="dl-schedule" class="primary" title="Every operation, one row each">⬇ Download schedule (CSV)</button>'
      + '<button id="dl-machine" title="Same schedule, grouped by machine. Post one at each machine.">⬇ Download machine-wise view</button>'
      + '<button id="dl-shiftwise" title="Grouped by shift. Hand this to the shift supervisors.">⬇ Download shift-wise schedule</button>'
      + '<button id="dl-delay" title="Per-order justification: why each order is delayed and by how much">⬇ Download delay justification</button>'
      + '<span class="muted"> (opens in Excel; print it for the floor)</span></div>';
  }

  html += '<div class="io">';
  html += `<div class="panel"><h3>Input</h3>${tableHtml(entry.input)}</div>`;
  if (key === "rule7") {
    html += `<div class="panel"><h3>Saved entries</h3>${actualsOutputHtml(entry.output, entry.actuals_ids)}</div>`;
  } else {
    html += `<div class="panel"><h3>Output</h3>${tableHtml(entry.output)}</div>`;
  }
  html += "</div>";
  if (entry.tables && entry.tables.length) {
    entry.tables.forEach((t) => {
      html += `<div class="panel extra-table"><h3>${escapeHtml(t.title)}</h3>${tableHtml(t.table)}</div>`;
    });
  }
  if (entry.notes && entry.notes.length) {
    html += '<div class="notes"><h3>Notes</h3><ul>';
    entry.notes.forEach((n) => (html += `<li>${escapeHtml(n)}</li>`));
    html += "</ul></div>";
  }
  root.innerHTML = html;
  if (key === "rule7") { if (!noActiveOrders) wireActualsForm(); wireRollback(); }
  if (key === "rule6") {
    const sched = $("dl-schedule");
    if (sched) sched.onclick = () => downloadCsv(`anvitech-schedule-${todayStamp()}.csv`, entry.output);
    // Delay justification: a server-built 2-sheet .xlsx (both roles since the
    // 2026-08-09 role-parity fix); a plain file download.
    const dly = $("dl-delay");
    if (dly) dly.onclick = () => { window.location.href = "/delay-report.xlsx"; };
    const mach = $("dl-machine");
    const mView = entry.tables && entry.tables[0] && entry.tables[0].table;
    if (mach && mView) mach.onclick = () => downloadCsv(`anvitech-machine-schedule-${todayStamp()}.csv`, mView);
    else if (mach) mach.style.display = "none";
    const shift = $("dl-shiftwise");
    if (shift && entry.shiftwise && entry.shiftwise.rows && entry.shiftwise.rows.length) {
      shift.onclick = () => downloadCsv(`anvitech-shiftwise-schedule-${todayStamp()}.csv`, entry.shiftwise);
    } else if (shift) shift.style.display = "none";   // hidden when operator logic is off
  }
}

// ---- CSV download (for printing schedules) ----
function formatDdmmyyyy(d) {
  return `${String(d.getDate()).padStart(2, "0")}-${String(d.getMonth() + 1).padStart(2, "0")}-${d.getFullYear()}`;
}
function todayStamp() {
  return formatDdmmyyyy(new Date());
}

function tableToCsv(table) {
  const esc = (v) => {
    let s = v === null || v === undefined ? "" : String(v);
    // Neutralize CSV formula injection: a leading =, +, -, @, tab, or CR
    // would be executed as a formula by spreadsheet apps that open the file.
    if (/^[=+\-@\t\r]/.test(s)) s = "'" + s;
    return /[",\n\r]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
  };
  const lines = [table.columns.map(esc).join(",")];
  table.rows.forEach((r) => lines.push(r.map(esc).join(",")));
  return lines.join("\r\n");
}
function downloadCsv(filename, table) {
  if (!table || !table.columns) return;
  const blob = new Blob(["﻿" + tableToCsv(table)], { type: "text/csv;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url; a.download = filename;
  document.body.appendChild(a); a.click(); a.remove();
  URL.revokeObjectURL(url);
}

// ---- Orders dashboard ----
async function renderOrders() {
  const root = mountFor("orders");
  if (!currentOrders) {
    try { currentOrders = (await (await fetch("/orders")).json()).orders; } catch (e) { currentOrders = null; }
  }
  const isAdmin = currentRole === "admin";
  let html = "";
  if (!currentOrders || !currentOrders.rows.length) {
    if (!planEverLoaded) {
      html += '<p class="placeholder">Loading your plan…</p>';
    } else {
      html += isAdmin
        ? '<p class="placeholder">No orders yet. Add orders on the Add New Orders tab to begin.</p>'
        : '<p class="placeholder">No orders yet. Ask an admin to add orders on the Add New Orders tab.</p>';
    }
    root.innerHTML = html; return;
  }
  // Commitment controls are admin-only (server enforces this too). Danger actions
  // (delete) live in a separate strip at the bottom, visually set apart.
  if (isAdmin && commitmentEnabled) {
    html += '<div class="ord-toolbar">'
      + '<button id="ord-commit-sel" class="ghost-btn" title="A label only. It does not change the machine schedule.">Commit selected</button> '
      + '<button id="ord-uncommit-sel" class="ghost-btn" title="A label only. It does not change the machine schedule.">Uncommit selected</button>'
      + '</div>';
  }
  html += orderTableHtml(currentOrders, isAdmin);
  html += '<p class="g-note">Pending = not started. Running = some production entered. Complete = closed on Daily Entry. '
    + (commitmentEnabled
       ? 'Lane: <strong>open</strong> = newly arrived · <strong>committed</strong> = promised to the customer. The plan keeps its finish date within 3 days of the promise. Commit an order once you\'ve told the customer a date. '
         + '<strong>Red</strong> "Current expected" = later than the Promised date shown in the same row (the order has slipped).'
       : '"Current expected" is when the plan expects this order to finish.')
    + ` <span class="new-badge">NEW</span> = added in the last ${NEW_ORDER_DAYS} days. Click a column heading to sort by it.`
    + (ordersSort ? ' <button id="ord-sort-reset" class="ghost-btn small" type="button">Back to delivery-date order</button>' : '')
    + '</p>';
  if (isAdmin) {
    html += '<div class="danger-strip">'
      + '<span class="danger-label">Danger zone</span>'
      + '<button id="ord-del-sel" class="danger">Delete selected</button> '
      + '<button id="ord-del-all" class="danger">Delete ALL data</button>'
      + '<span class="muted"> · deletes permanently from the database (and their production entries)</span></div>';
  }
  root.innerHTML = html;
  const reset = $("ord-sort-reset");
  if (reset) reset.onclick = () => {
    ordersSort = null;
    try { localStorage.removeItem(ORDERS_SORT_KEY); } catch (e) { /* per-viewer only */ }
    renderOrders();
  };
  root.querySelectorAll("th.sortable").forEach((el) => {
    el.onclick = () => setOrdersSort(el.dataset.sort);
  });
  if (isAdmin) { wireOrdersDelete(); wireOrdersCommit(); }
}

// "DD-MM-YYYY" -> Date, or null if unparseable (used to compare Promised vs
// Current expected for the slip highlight).
function ddmmyyyyToDate(s) {
  const p = String(s || "").split("-");
  if (p.length !== 3) return null;
  const d = new Date(+p[2], +p[1] - 1, +p[0]);
  return isNaN(d.getTime()) ? null : d;
}
// ISO "YYYY-MM-DD" -> Date, or null.
function isoToDate(s) {
  if (!s) return null;
  const d = new Date(String(s) + "T00:00:00");
  return isNaN(d.getTime()) ? null : d;
}

// Orders tab sorting (2026-10-27, director: a new order merged into the list and he
// could not find it). Click a header to sort by it, again to reverse. Remembered per
// browser; null = the server's order (delivery date). Completed orders stay last.
const ORDERS_SORT_KEY = "anvitech.ordersSort";
const NEW_ORDER_DAYS = 7;
const EXPECTED_COL = "Current expected";
let ordersSort = (() => {
  try { const v = JSON.parse(localStorage.getItem(ORDERS_SORT_KEY) || "null"); return v && v.col ? v : null; }
  catch (e) { return null; }
})();

function setOrdersSort(col) {
  if (ordersSort && ordersSort.col === col) ordersSort = { col, dir: -ordersSort.dir };
  else ordersSort = { col, dir: 1 };
  try { localStorage.setItem(ORDERS_SORT_KEY, JSON.stringify(ordersSort)); } catch (e) { /* per-viewer only */ }
  renderOrders();
}

// A sortable value for one cell: DD-MM-YYYY and ISO dates as dates, numbers as
// numbers, blanks last, anything else as text with its digits read as numbers
// (so SO 26-27SO99 sorts before 26-27SO100).
function orderSortValue(v) {
  const s = v === null || v === undefined ? "" : String(v).trim();
  if (!s) return null;
  if (/^\d{2}-\d{2}-\d{4}$/.test(s)) return ddmmyyyyToDate(s);
  if (/^\d{4}-\d{2}-\d{2}/.test(s)) return isoToDate(s.slice(0, 10));
  if (typeof v === "number" || /^-?\d+(\.\d+)?$/.test(s)) return Number(s);
  return s;
}
function compareOrderValues(a, b) {
  if (a === null && b === null) return 0;
  if (a === null) return 1;
  if (b === null) return -1;
  if (a instanceof Date && b instanceof Date) return a - b;
  if (typeof a === "number" && typeof b === "number") return a - b;
  return String(a).localeCompare(String(b), undefined, { numeric: true, sensitivity: "base" });
}

// Added in the last NEW_ORDER_DAYS days (Added on = the ISO day it entered the book).
function isNewOrder(addedIso) {
  const added = isoToDate(String(addedIso || "").slice(0, 10));
  const today = isoToDate(todayIso());
  if (!added || !today) return false;
  const days = Math.round((today - added) / 86400000);
  return days >= 0 && days < NEW_ORDER_DAYS;
}

function orderTableHtml(table, showSelect) {
  const sIdx = table.columns.indexOf("Status");
  const soIdx = table.columns.indexOf("SO No");
  const itemIdx = table.columns.indexOf("Item Code");
  const laneIdx = table.columns.indexOf("Lane");
  const promIdx = table.columns.indexOf("Promised");
  const addedIdx = table.columns.indexOf("Added on");
  // While the commit/uncommit feature is hidden, Lane and Promised are dropped
  // from the table entirely — they only mean anything alongside those controls.
  // "Added on" only drives the NEW tag; it is not a column on screen.
  const hidden = new Set([addedIdx].concat(commitmentEnabled ? [] : [laneIdx, promIdx])
    .filter((i) => i >= 0));
  const expOf = (row) => {
    const key = String(soIdx >= 0 ? row[soIdx] : "") + "\x1f" + String(itemIdx >= 0 ? row[itemIdx] : "");
    return currentExpected ? currentExpected[key] : null;
  };
  let rows = table.rows;
  if (ordersSort) {
    const ci = ordersSort.col === EXPECTED_COL ? -1 : table.columns.indexOf(ordersSort.col);
    if (ci >= 0 || ordersSort.col === EXPECTED_COL) {
      const val = (r) => orderSortValue(ci >= 0 ? r[ci] : expOf(r));
      const done = (r) => (sIdx >= 0 && String(r[sIdx]) === "Complete" ? 1 : 0);
      rows = rows.map((r, n) => [r, n]).sort((x, y) =>
        (done(x[0]) - done(y[0]))
        || (ordersSort.dir * compareOrderValues(val(x[0]), val(y[0])))
        || (x[1] - y[1])).map((p) => p[0]);
    }
  }
  const th = (c) => {
    const on = ordersSort && ordersSort.col === c;
    const arrow = on ? (ordersSort.dir > 0 ? " ▲" : " ▼") : "";
    return `<th class="sortable${on ? " sorted" : ""}" data-sort="${escapeHtml(c)}" title="Sort by ${escapeHtml(c)}">${escapeHtml(c)}${arrow}</th>`;
  };
  let h = '<div class="table-wrap"><table class="orders-table"><thead><tr>';
  if (showSelect) h += '<th><input type="checkbox" id="ord-all-check" title="select all"></th>';
  table.columns.forEach((c, i) => { if (!hidden.has(i)) h += th(c); });
  h += th(EXPECTED_COL);
  h += "</tr></thead><tbody>";
  rows.forEach((row) => {
    const so = soIdx >= 0 ? String(row[soIdx]) : "";
    const item = itemIdx >= 0 ? String(row[itemIdx]) : "";
    const fresh = addedIdx >= 0 && isNewOrder(row[addedIdx])
      && !(sIdx >= 0 && String(row[sIdx]) === "Complete");
    h += fresh ? `<tr class="row-new" title="Added on ${escapeHtml(isoToDdmmyyyy(String(row[addedIdx]).slice(0, 10)))}">` : "<tr>";
    // An order is the (SO#, item) pair — carry both so delete targets the exact line.
    if (showSelect) h += `<td><input type="checkbox" class="ordsel" data-so="${escapeHtml(so)}" data-item="${escapeHtml(item)}"></td>`;
    row.forEach((cell, i) => {
      if (hidden.has(i)) return;
      const v = cell === null || cell === undefined ? "" : String(cell);
      if (i === soIdx && fresh) h += `<td>${escapeHtml(v)} <span class="new-badge">NEW</span></td>`;
      else if (i === sIdx) h += `<td><span class="status-pill status-${v.toLowerCase()}">${escapeHtml(v)}</span></td>`;
      else if (i === laneIdx) h += `<td><span class="lane-badge lane-${v.toLowerCase()}">${escapeHtml(v)}</span></td>`;
      else h += `<td>${escapeHtml(v)}</td>`;
    });
    // Current expected: look up the plan's expected completion for this (SO, item);
    // only populated after a Plan run (currentExpected comes from /run, not /orders).
    const key = so + "\x1f" + item;
    const expIso = currentExpected ? currentExpected[key] : null;
    const expDisp = expIso ? isoToDdmmyyyy(expIso) : "";
    // The red "slipped" flag compares against Promised, so it goes with the lanes.
    const promised = (commitmentEnabled && promIdx >= 0) ? String(row[promIdx] || "") : "";
    const promD = promised ? ddmmyyyyToDate(promised) : null;
    const expD = expIso ? isoToDate(expIso) : null;
    const slip = promD && expD && expD > promD;
    h += `<td class="${slip ? "slip" : ""}">${escapeHtml(expDisp)}</td>`;
    h += "</tr>";
  });
  return h + "</tbody></table></div>";
}

// A destructive action guarded by re-entering the admin password. ``doFetch(pw)``
// must return the fetch Response; on 403 the modal stays open with an error and
// lets the user retry; Cancel/Escape aborts. Resolves to true on success.
function deleteWithPassword(message, doFetch) {
  return new Promise((resolve) => {
    const ov = document.createElement("div");
    ov.className = "modal-overlay";
    ov.innerHTML = `
      <div class="modal">
        <h3>⚠ Confirm deletion</h3>
        <p>${escapeHtml(message)}</p>
        <p class="muted">This cannot be undone. Enter your password to continue.</p>
        <input id="pw-confirm" type="password" placeholder="Password" autocomplete="off" />
        <div class="modal-err" id="pw-err"></div>
        <div class="modal-actions">
          <button id="pw-cancel">Cancel</button>
          <button id="pw-ok" class="danger">Delete</button>
        </div>
      </div>`;
    document.body.appendChild(ov);
    const input = ov.querySelector("#pw-confirm");
    const err = ov.querySelector("#pw-err");
    const ok = ov.querySelector("#pw-ok");
    const done = (v) => { ov.remove(); resolve(v); };
    setTimeout(() => input.focus(), 0);

    const submit = async () => {
      const pw = input.value;
      if (!pw) { err.textContent = "Enter your password."; return; }
      ok.disabled = true; err.textContent = "Checking…";
      try {
        const res = await doFetch(pw);
        if (res.status === 403) { err.textContent = "Password incorrect. Try again."; ok.disabled = false; input.select(); return; }
        if (!res.ok) { err.textContent = "Failed: " + (await res.text()); ok.disabled = false; return; }
        done(true);
      } catch (e) { err.textContent = "Error: " + e.message; ok.disabled = false; }
    };
    ov.querySelector("#pw-cancel").onclick = () => done(false);
    ok.onclick = submit;
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") submit();
      if (e.key === "Escape") done(false);
    });
    ov.addEventListener("click", (e) => { if (e.target === ov) done(false); });
  });
}

function wireOrdersDelete() {
  const allCheck = $("ord-all-check");
  if (allCheck) allCheck.onclick = () => {
    document.querySelectorAll(".ordsel").forEach((c) => (c.checked = allCheck.checked));
  };
  const delSel = $("ord-del-sel");
  if (delSel) delSel.onclick = async () => {
    const sel = [...document.querySelectorAll(".ordsel:checked")].map((c) => [c.dataset.so, c.dataset.item]);
    if (!sel.length) { setStatus("Select at least one order to delete.", true); return; }
    const okd = await deleteWithPassword(
      `Permanently delete ${sel.length} order(s) and their production data?`,
      (pw) => fetch("/orders/delete", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ orders: sel, password: pw }),
      }));
    if (!okd) { setStatus("Delete cancelled."); return; }
    setStatus(`Deleted ${sel.length} order(s).`);
    currentOrders = null; await runPlan();
  };
  const delAll = $("ord-del-all");
  if (delAll) delAll.onclick = async () => {
    const okd = await deleteWithPassword(
      "Permanently delete ALL orders and production data from the database?",
      (pw) => fetch("/orders/clear", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password: pw }),
      }));
    if (!okd) { setStatus("Delete cancelled."); return; }
    setStatus("All orders deleted.");
    currentOrders = null; await runPlan();
  };
}

// Selected (SO, item) pairs from the order-book checkboxes.
function selectedOrderPairs() {
  return [...document.querySelectorAll(".ordsel:checked")].map((c) => [c.dataset.so, c.dataset.item]);
}

// Wire the Commit / Uncommit toolbar buttons (admin only).
function wireOrdersCommit() {
  const commitBtn = $("ord-commit-sel");
  if (commitBtn) commitBtn.onclick = async () => {
    const sel = selectedOrderPairs();
    if (!sel.length) { setStatus("Select orders to commit.", true); return; }
    try {
      const res = await fetch("/orders/commit", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ orders: sel }),
      });
      if (!res.ok) { setStatus("Commit failed: " + (await res.text()), true); return; }
      setStatus(`Committed ${sel.length} order(s).`);
      currentOrders = null; await runPlan();
    } catch (e) { setStatus("Commit error: " + e.message, true); }
  };

  const uncommitBtn = $("ord-uncommit-sel");
  if (uncommitBtn) uncommitBtn.onclick = async () => {
    const sel = selectedOrderPairs();
    if (!sel.length) { setStatus("Select orders to uncommit.", true); return; }
    try {
      const res = await fetch("/orders/uncommit", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ orders: sel }),
      });
      if (!res.ok) { setStatus("Uncommit failed: " + (await res.text()), true); return; }
      setStatus(`Uncommitted ${sel.length} order(s).`);
      currentOrders = null; await runPlan();
    } catch (e) { setStatus("Uncommit error: " + e.message, true); }
  };
}

// ---- Gantt ----
function renderGantt() {
  const root = mountFor("gantt");
  if (!currentGantt) {
    root.innerHTML = planEverLoaded
      ? '<p class="placeholder">No schedule yet. Add orders on the Orders tab first.</p>'
      : '<p class="placeholder">Loading your plan…</p>';
    return;
  }
  const g = currentGantt;
  if (!g.rows || !g.rows.length) {
    root.innerHTML = '<p class="placeholder">No schedule yet. Add orders on the Orders tab first.</p>';
    return;
  }
  const DAYW = ganttDayWidth, axisW = g.num_days * DAYW;
  const monthCells = g.months.map((m) => `<div class="g-month" style="width:${m.days * DAYW}px">${escapeHtml(m.label)}</div>`).join("");
  const dayCells = g.days.map((d) => `<div class="g-day${d.working ? "" : " g-off"}" style="width:${DAYW}px">${d.day} ${escapeHtml(d.month.slice(0, 3))}</div>`).join("");
  // Day-level chart: one column per day, no hour ruler. Day gridlines only,
  // with non-working days (Thursdays / holidays) shaded behind the bars.
  const grid = `repeating-linear-gradient(to right, transparent 0, transparent ${DAYW - 1}px, var(--border) ${DAYW - 1}px, var(--border) ${DAYW}px)`;
  const offDays = g.days.map((d, i) => d.working ? "" : `<div class="g-offday" style="left:${i * DAYW}px;width:${DAYW}px"></div>`).join("");
  const dateOnly = (s) => String(s).split(" ")[0];   // "DD-MM-YYYY HH:MM" -> "DD-MM-YYYY"

  const rowsHtml = g.rows.map((r) => {
    const lanes = r.bars.map((b) => {
      const left = b.offset_days * DAYW, w = Math.max(b.duration_days * DAYW, 8);
      const d0 = dateOnly(b.start), d1 = dateOnly(b.end);
      const dates = (d1 === d0) ? d0 : `${d0} → ${d1}`;
      const op = b.operator ? ` · ${b.operator}` : "";
      const tip = `${b.process} · ${b.machine}${op} · ${d0}${d1 !== d0 ? " → " + d1 : ""} · qty ${b.qty}`;
      // Wide bars (multi-day, e.g. OS turnaround) show the dates INSIDE at their start
      // so they stay on-screen; narrow bars show the dates just after the bar.
      const wide = w >= 220;
      const label = wide ? `${b.process} · ${dates}` : b.process;
      const after = wide ? "" : `<div class="g-bar-dates" style="left:${left + w + 6}px">${escapeHtml(dates)}</div>`;
      return `<div class="g-lane">`
        + `<div class="g-bar" style="left:${left}px;width:${w}px;background:${b.color}" title="${escapeHtml(tip)}">${escapeHtml(label)}</div>`
        + after
        + `</div>`;
    }).join("");
    const st = r.status || "";
    // Flag orders whose expected completion falls after the SO delivery date (late).
    const toDate = (s) => { const p = String(s).split("-"); return p.length === 3 ? new Date(+p[2], +p[1] - 1, +p[0]) : null; };
    const dd = toDate(r.so_delivery_date), cc = toDate(r.completion);
    const late = dd && cc && cc > dd;
    return `<tr>
      <td>${escapeHtml(r.item_name)}</td><td>${escapeHtml(r.item_code)}</td>
      <td>${escapeHtml(r.so_no)}</td><td>${r.so_qty}</td><td>${escapeHtml(r.so_delivery_date)}</td>
      <td class="${late ? "g-late" : ""}" title="${late ? "Finishes after the SO delivery date" : "On time"}">${escapeHtml(r.completion || "")}</td>
      <td>${st ? `<span class="status-pill status-${st.toLowerCase()}">${escapeHtml(st)}</span>` : ""}</td>
      <td class="g-timeline"><div class="g-lanes" style="width:${axisW}px;background-image:${grid}">${offDays}${lanes}</div></td>
    </tr>`;
  }).join("");

  const legend = Object.entries(g.machine_colors).map(([m, c]) => `<span class="g-leg"><span class="g-chip" style="background:${c}"></span>${escapeHtml(m)}</span>`).join("");
  root.innerHTML = `
    <div class="g-toolbar">Zoom <button id="g-zoom-out">−</button> <button id="g-zoom-in">+</button>
      <span class="muted">Each column is one day. Grey columns are Thursday or a holiday, when the shop is closed.</span></div>
    <div class="g-scroll"><table class="g-table"><thead>
      <tr><th class="g-corner" colspan="7" rowspan="2">Dates →</th>
          <th class="g-axis"><div class="g-band" style="width:${axisW}px">${monthCells}</div></th></tr>
      <tr><th class="g-axis"><div class="g-band" style="width:${axisW}px">${dayCells}</div></th></tr>
      <tr><th>Item name</th><th>Item Code</th><th>SO No</th><th>SO Qty</th><th>SO Delivery Date</th><th>Expected completion</th><th>Status</th>
          <th class="g-axis"><div class="g-band" style="width:${axisW}px"></div></th></tr>
    </thead><tbody>${rowsHtml}</tbody></table></div>
    <div class="g-legend"><strong>Bar colour = machine:</strong> ${legend}</div>
    <p class="g-note">"OS / Outsourced" and "Off-machine" are not real machines. They show work sent outside the shop, or a paperwork step.</p>
    <p class="g-note">Each bar is one job, shown on the day(s) it runs. Hover a bar to see the machine, operator, time and quantity. If <strong>Expected completion</strong> is red, the order will finish after its SO Delivery Date, so it is late.</p>`;
  $("g-zoom-in").onclick = () => { ganttDayWidth = Math.min(ganttDayWidth + 40, 560); renderGantt(); };
  $("g-zoom-out").onclick = () => { ganttDayWidth = Math.max(ganttDayWidth - 40, 80); renderGantt(); };
  fitGantt();
}

// Size the Gantt scroll area to fill from its top down to near the window's bottom, so its
// HORIZONTAL scrollbar is always pinned to the bottom of the screen — visible no matter how
// far down you scroll the rows (instead of dropping below the fold on a tall chart).
function fitGantt() {
  const gs = document.querySelector("#view-gantt .g-scroll");
  if (!gs) return;
  const top = gs.getBoundingClientRect().top;   // distance from the window top to the chart
  gs.style.maxHeight = Math.max(320, window.innerHeight - top - 24) + "px";
}
window.addEventListener("resize", () => {
  if (document.getElementById("view-gantt")?.classList.contains("active")) fitGantt();
});

// ---- Analytics ----
function renderAnalytics() {
  const root = mountFor("analytics");
  const a = currentTrace && currentTrace.analytics;
  if (!a || !a.machines || !a.machines.length) {
    root.innerHTML = planEverLoaded
      ? '<p class="placeholder">Nothing to show yet. Add orders on the Orders tab, then this page shows how busy your machines and people are.</p>'
      : '<p class="placeholder">Loading your plan…</p>';
    return;
  }
  const h = a.headline || {};
  const pct = (v) => v == null ? "-" : v + "%";
  const cls = (s) => s === "bottleneck" ? "hot" : s === "under-used" ? "cold" : s === "process" ? "proc" : "ok";

  // one utilization row: status dot · name (+ muted sub) · track/fill bar · value
  const row = (label, sub, v, s) => {
    const c = cls(s);
    const w = Math.max(Math.min(v == null ? 0 : v, 100), v ? 2 : 0);
    return `<div class="au-row">
      <span class="au-dot au-${c}"></span>
      <div class="au-name" title="${escapeHtml(label)}">${escapeHtml(label)}${sub ? `<span>${escapeHtml(sub)}</span>` : ""}</div>
      <div class="au-track"><div class="au-fill au-${c}" style="width:${w}%"></div></div>
      <div class="au-val au-${c}">${pct(v)}</div>
    </div>`;
  };

  // collapsible raw-numbers table (declutters — bars are the primary view)
  const table = (rows) => {
    if (!rows.length) return "";
    const cols = Object.keys(rows[0]).filter((c) => c !== "Status");
    const th = cols.map((c) => `<th>${escapeHtml(c)}</th>`).join("");
    const tr = rows.map((r) => "<tr>" + cols.map((c) =>
      `<td>${escapeHtml(String(r[c] == null ? "-" : r[c]))}</td>`).join("") + "</tr>").join("");
    return `<details class="a-more"><summary>Show numbers</summary>
      <div class="table-wrap"><table><thead><tr>${th}</tr></thead><tbody>${tr}</tbody></table></div></details>`;
  };

  // --- KPI cards ---
  const b = h.bottleneck;
  const nMach = a.machines.length;
  const kpis = `<div class="a-kpis">
    <div class="a-kpi hot">
      <span class="a-kpi-lab">Busiest machine</span>
      <span class="a-kpi-val">${b ? escapeHtml(b.Machine) : "-"}</span>
      <span class="a-kpi-sub">${b ? pct(b["Utilization %"]) + " busy, it is holding up the rest of the plan" : "no machines yet"}</span>
    </div>
    <div class="a-kpi">
      <span class="a-kpi-lab">Average machine use</span>
      <span class="a-kpi-val">${pct(h.avg_machine_util)}</span>
      <span class="a-kpi-sub">across ${nMach} machine${nMach === 1 ? "" : "s"}</span>
    </div>
    <div class="a-kpi">
      <span class="a-kpi-lab">Scheduled work</span>
      <span class="a-kpi-val">${Math.round(h.total_busy_hrs || 0)}<span class="a-kpi-unit">hrs</span></span>
      <span class="a-kpi-sub">total machine time</span>
    </div>
    <div class="a-kpi">
      <span class="a-kpi-lab">Total plan length</span>
      <span class="a-kpi-val">${h.makespan_days || "?"}<span class="a-kpi-unit">days</span></span>
      <span class="a-kpi-sub">days from the first scheduled job to the last</span>
    </div>
  </div>`;

  const legend = `<span class="a-legend">
    <span class="au-dot au-hot"></span>very busy, 85% or more
    <span class="au-dot au-ok"></span>normal
    <span class="au-dot au-cold"></span>mostly idle, 30% or less</span>`;

  const machineBars = a.machines.map((m) => row(m.Machine, m.Type, m["Utilization %"], m.Status)).join("");
  const groupBars = a.machine_groups.map((g) =>
    row(g.Type, g.Machines + (g.Machines === 1 ? " machine" : " machines"), g["Utilization %"], g.Status)).join("");
  const opBars = a.operators.length
    ? a.operators.map((o) => row(o.Operator, "", o["Utilization %"], o.Status)).join("")
    : '<p class="a-empty">Operator reports are off. Tick <strong>Show operator reports</strong> in Settings to see how busy each person is.</p>';
  // Honest capacity gap: shift segments no qualified operator was free to man
  // (never billed to a person, so nobody can show over 100%).
  const unstaffedNote = (h.unstaffed_hrs || 0) > 0
    ? `<p class="a-empty">⚠ <strong>${Math.round(h.unstaffed_hrs)} hrs</strong> of planned work has nobody free to run it, because every operator who can run that machine is already busy that shift. Those shifts need more people.</p>`
    : "";
  const procBars = a.processes.map((p) => row(p.Process, p.Machines, p["Share %"], "process")).join("");

  root.innerHTML = `
    <div class="a-head">
      <span class="a-window">${a.window ? "Current plan · " + escapeHtml(a.window.start + " → " + a.window.end) : ""}</span>
    </div>
    ${kpis}
    <div class="a-grid">
      <section class="a-card">
        <div class="a-card-head"><h3>How busy your machines are</h3>${legend}</div>
        <div class="au-list">${machineBars}</div>
        <div class="a-subhead">By machine type</div>
        <div class="au-list">${groupBars}</div>
        ${table(a.machines)}
      </section>
      <section class="a-card">
        <div class="a-card-head"><h3>How busy your operators are</h3></div>
        <div class="au-list">${opBars}</div>
        ${unstaffedNote}
        ${a.operators.length ? table(a.operators) : ""}
      </section>
      <section class="a-card a-span">
        <div class="a-card-head"><h3>Where the work goes</h3><span class="muted">how big each job type's share of the total work is. This is not a busy or idle score.</span></div>
        <div class="au-list au-cols">${procBars}</div>
        ${table(a.processes)}
      </section>
    </div>
    <p class="a-foot"><strong>How to read this.</strong> How busy = hours worked, divided by the hours that machine or person could have worked in this plan. It is not the full calendar: Thursdays, holidays and any days an operator was marked absent are already left out. So a one shift hand station and a two shift CNC can both show 60% and it means the same thing. A <span class="au-t hot">very busy</span> machine is slowing the whole plan down and needs attention first. A <span class="au-t cold">mostly idle</span> one has room for more work. The last chart shows how big each job type's share of the work is, not how busy anyone is.</p>`;
}

// ---- Rule 8 daily entry form ----
async function ensureItems() {
  if (ITEMS) return ITEMS;
  try { ITEMS = await (await fetch("/items")).json(); } catch (e) { ITEMS = { items: {} }; }
  return ITEMS;
}
// A Daily Entry field: its name, the plain line under it saying what to type
// (owner, 2026-10-07: the floor must read what a field is for), then the input.
function efield(cls, label, hint, inner) {
  return `<label class="efield ${cls}"><span class="elabel">${label}<span class="ehint">${hint}</span></span>${inner}</label>`;
}
function fy(label, hint, inner) { return efield("fy", label, hint, inner); }
function fr(label, hint, inner) { return efield("fr", label, hint, inner); }

function actualsFormHtml() {
  const today = new Date().toISOString().slice(0, 10);
  const left =
    fy("Date", "The day this work was done.", `<input id="a-date" type="date" value="${today}" /> <span id="a-date-echo" class="date-echo"></span>`) +
    fy("Shift", "Which shift did the work.", `<select id="a-shift"><option value="1st shift">1st shift</option><option value="2nd shift">2nd shift</option></select>`) +
    fr("Operator", "Who ran the machine. Leave empty for outside (OS) steps.", `<select id="a-operator"><option value="">Select operator</option></select>`) +
    fr("SO No", "Which order this work is for. Pick the SO first.", `<select id="a-so"><option value="">Select SO No</option></select>`) +
    fr("Item Code", "Which item of that SO. Pick it after the SO.", `<select id="a-item"><option value="">Select SO No first</option></select>`) +
    fr("Item Name", "The item's name. Already filled in.", `<input id="a-itemname" readonly />`) +
    fr("Process", "Which step of the job you are entering.", `<select id="a-process"></select>`) +
    `<div id="a-outstanding" class="a-outstanding"></div>` +
    fr("Machine", "The machine the work was done on.", `<select id="a-machine"><option value="">-</option></select>`) +
    fr("Cycle Time (min per piece)", "Minutes for one piece. Already filled in.", `<input id="a-cycle" readonly />`);
  const right =
    // Fixed by the shift (owner, 2026-10-07): 630 for 1st shift, 570 for 2nd.
    fr("Minutes Available in Shift", "The working minutes of this shift. Already filled in.", `<input id="a-mins" type="number" min="0" value="" readonly />`) +
    fy("Qty Produced (good pieces)", "Number of good pieces made.", `<input id="a-prod" type="number" min="0" value="" />`) +
    fy("Qty Rejected (bad pieces)", "Number of bad pieces.", `<input id="a-rej" type="number" min="0" value="" />`) +
    fy("Standard Setting Time (min)", "How long a setup on this machine normally takes. The default is 90 minutes. Change it if this job's setup takes more or less time.", `<input id="a-stdsetup" type="number" min="0" value="" />`) +
    fy("Actual Setting Time (min)", "How many minutes the setup actually took today. Enter 0 if no setup was done (the job continued from the last shift).", `<input id="a-setup" type="number" min="0" value="" />`) +
    fy("No Power (min)", "Minutes the machine stopped because there was no power.", `<input id="a-nopower" type="number" min="0" value="" />`) +
    fy("No Operator (min)", "Minutes the machine stood because nobody was running it.", `<input id="a-noop" type="number" min="0" value="" />`) +
    fy("Tool Problem (min)", "Minutes lost because of a tool problem.", `<input id="a-tool" type="number" min="0" value="" />`) +
    fy("Machine Breakdown (min)", "Minutes the machine was broken down.", `<input id="a-mbd" type="number" min="0" value="" />`) +
    fy("No Load (min)", "Minutes the machine had no job to run.", `<input id="a-noload" type="number" min="0" value="" />`) +
    fy("Other Work (min)", "Minutes the operator spent on other work instead of this job.", `<input id="a-other" type="number" min="0" value="" />`) +
    fy("Remarks", "Anything else to note.", `<textarea id="a-remarks" rows="2"></textarea>`);
  return `
    <div class="entry-legend"><span class="lg lg-y">Type this yourself</span><span class="lg lg-r">Pick from the list</span></div>
    <div class="entry-grid"><div class="entry-col">${left}</div><div class="entry-col">${right}</div></div>
    <button id="a-save" class="primary">Save daily entry</button>
    <button id="a-mark-complete" class="ghost-btn" title="Close this order for good. You only need the SO No and Item Code, nothing else.">✓ Mark this SO+item complete</button>
    <div class="optimize-done-row">
      <button id="optimize-done" class="primary">Done entering: update plan</button>
      <span id="optimize-done-status" class="status">${escapeHtml(lastDoneStatus)}</span>
    </div>
    <p class="explainer">Save records your entry right away. It does <b>not</b> rebuild the
      schedule, so you can punch quickly without waiting. Click <b>Done entering: update
      plan</b> once you're finished for the day to refresh the plan from everything you
      entered. It takes a few seconds. Jobs keep their machines; only times change.</p>`;
}

// Populate the Capture Actuals Operator dropdown from the app-owned operator
// table (GET /operators — role-open, same list either role sees on Settings).
async function fillOperatorDropdown() {
  const sel = $("a-operator");
  if (!sel) return;
  try {
    const res = await fetch("/operators");
    if (!res.ok) return;
    const data = await res.json();
    const rows = data.operators || [];
    const keep = sel.value;
    sel.innerHTML = `<option value="">Select operator</option>`
      + rows.map((o) => `<option value="${escapeHtml(o.name)}">${escapeHtml(o.name)}</option>`).join("");
    if (keep) sel.value = keep;
  } catch (e) { /* dropdown stays empty; required-field check + server 400 are the backstop */ }
}

// Populate the Shift dropdown with exactly the values /items advertises (falls
// back to the current two-shift vocabulary if the fetch hasn't landed yet), so
// the operator can no longer free-type shift text the report can't recognize.
function fillShiftDropdown() {
  const sel = $("a-shift");
  if (!sel) return;
  const list = (ITEMS && ITEMS.shifts && ITEMS.shifts.length) ? ITEMS.shifts : ["1st shift", "2nd shift"];
  const keep = sel.value;
  sel.innerHTML = list.map((s) => `<option value="${escapeHtml(s)}">${escapeHtml(s)}</option>`).join("");
  sel.value = list.includes(keep) ? keep : list[0];
}

// Populate the SO No dropdown with every SO from the orders tab.
function fillSoDropdown() {
  const sel = $("a-so");
  if (!sel) return;
  // Only ACTIVE (open) orders — you don't punch production for a completed/archived
  // order (and a stray punch on one would wrongly advance the plan clock).
  const list = (ITEMS && ITEMS.open_so_nos) ? ITEMS.open_so_nos
             : (ITEMS && ITEMS.so_nos) ? ITEMS.so_nos : [];
  sel.innerHTML = `<option value="">Select SO No</option>`
    + list.map((s) => `<option value="${escapeHtml(s)}">${escapeHtml(s)}</option>`).join("");
}

// Step 2 of the picker: selecting an SO No fills the Item Code dropdown with THAT
// SO's open item lines (an SO number can carry several items, so the operator picks
// which one). A lone item auto-selects; then item name + process dropdown follow.
function fillItemFromSO() {
  const so = $("a-so").value.trim();
  const map = ITEMS && ITEMS.so_to_items ? ITEMS.so_to_items : {};
  const lines = map[so] || [];
  const sel = $("a-item");
  if (!lines.length) {
    sel.innerHTML = `<option value="">Select SO No first</option>`;
  } else {
    const head = lines.length > 1 ? `<option value="">Select item</option>` : "";
    sel.innerHTML = head + lines.map((l) =>
      `<option value="${escapeHtml(l.item_code)}">${escapeHtml(l.item_code)}${l.item_name ? " - " + escapeHtml(l.item_name) : ""}</option>`
    ).join("");
    if (lines.length === 1) sel.value = lines[0].item_code;   // only one → pick it
  }
  fillItemMeta();
}

function fillItemMeta() {
  const code = $("a-item").value.trim();
  if (!code) {
    $("a-itemname").value = "";
    $("a-process").innerHTML = `<option value="">-</option>`;
    return;
  }
  const meta = ITEMS && ITEMS.items ? ITEMS.items[code] : null;
  if (meta) {
    $("a-itemname").value = meta.item_name || "";
    $("a-process").innerHTML = meta.processes.map((p) => `<option value="${escapeHtml(p)}">${escapeHtml(p)}</option>`).join("");
  } else {
    $("a-itemname").value = "(unknown item code)";
    $("a-process").innerHTML = `<option value="">-</option>`;
  }
}

// ---- Production analysis inputs (report only, the planner never reads them) ----
// The machine list puts the machines this routing step names first, then every
// other machine; picking one fills its standard setting time. Cycle time is shown
// from the Process Master (the server reads it again on save, it is never sent).
function fillAnalysisFields() {
  const code = $("a-item") ? $("a-item").value.trim() : "";
  const proc = $("a-process") ? $("a-process").value : "";
  const meta = ITEMS && ITEMS.items ? ITEMS.items[code] : null;
  const info = meta && meta.process_info ? meta.process_info[proc] : null;
  const ct = info ? info.cycle_time : null;
  $("a-cycle").value = ct === null || ct === undefined ? (info ? "no cycle time on file" : "") : ct;
  const step = info ? info.machines : [];
  const all = (ITEMS && ITEMS.machines) || [];
  const others = all.filter((m) => !step.includes(m.id));
  const opt = (id, name) => `<option value="${escapeHtml(id)}">${escapeHtml(id)}${name && name !== id ? " - " + escapeHtml(name) : ""}</option>`;
  const byId = Object.fromEntries(all.map((m) => [m.id, m]));
  $("a-machine").innerHTML = `<option value="">-</option>`
    + (step.length ? `<optgroup label="For this step">${step.map((id) => opt(id, byId[id] && byId[id].name)).join("")}</optgroup>` : "")
    + (others.length ? `<optgroup label="Other machines">${others.map((m) => opt(m.id, m.name)).join("")}</optgroup>` : "");
  $("a-machine").value = step.length ? step[0] : "";
  fillStdSetup();
}

function fillStdSetup() {
  const id = $("a-machine").value;
  const m = ((ITEMS && ITEMS.machines) || []).find((x) => x.id === id);
  $("a-stdsetup").value = m ? m.std_setup_min : (id ? "" : 0);
}

function fillShiftMinutes() {
  const mins = ITEMS && ITEMS.shift_minutes ? ITEMS.shift_minutes[$("a-shift").value] : null;
  if (mins !== null && mins !== undefined) $("a-mins").value = mins;
}

// ---- What this step still owes (2026-08-28 spec) --------------------------
// Two SO lines on the same item code are clubbed into one batch, so the floor sees
// one pile of identical parts. The operator used to leave this tab and work out on
// the Orders tab which SO a counted quantity belonged to; that lookup is slow and
// gets skipped when he is rushing. These functions put the answer on the screen he
// is already on.

// MUST mirror engine/orderbook.entry_key exactly: same separator, same order.
// The separator is written as the \u001f ESCAPE, never as a literal invisible
// character, so it survives copy-paste and stays visible in review.
function jsEntryKey(soNo, itemCode) { return soNo + "\u001f" + itemCode; }

function progressEntry(soNo, itemCode) {
  const p = ITEMS && ITEMS.progress ? ITEMS.progress[jsEntryKey(soNo, itemCode)] : null;
  return p || null;
}

function stepOf(entry, processName) {
  if (!entry || !entry.steps) return null;
  return entry.steps.find((s) => s.process === processName) || null;
}

// Every open SO carrying this item code, soonest delivery first. One entry means
// there is nothing to confuse and the comparison table is not drawn at all.
function sosForItem(itemCode) {
  const list = (ITEMS && ITEMS.item_to_sos && ITEMS.item_to_sos[itemCode]) || [];
  return list
    .map((so) => progressEntry(so, itemCode))
    .filter(Boolean)
    .sort((a, b) => (a.delivery_date < b.delivery_date ? -1
                   : a.delivery_date > b.delivery_date ? 1
                   : a.so_no < b.so_no ? -1 : 1));
}

function qty(n) { return Number(n).toLocaleString("en-IN"); }

function renderOutstanding() {
  const mount = $("a-outstanding");
  if (!mount) return;
  const so = $("a-so").value.trim();
  const item = $("a-item").value.trim();
  const proc = $("a-process").value;
  const entry = so && item ? progressEntry(so, item) : null;
  const step = stepOf(entry, proc);
  if (!entry || !step) { mount.innerHTML = ""; return; }

  const others = sosForItem(item);
  let club = "";
  if (others.length > 1) {
    const rows = others.map((e) => {
      const s = stepOf(e, proc);
      const picked = e.so_no === so;
      const cells = `<td>${escapeHtml(e.so_no)}</td>`
        + `<td>${escapeHtml(isoToDdmmyyyy(e.delivery_date))}</td>`
        + `<td class="num">${qty(e.ordered)}</td>`
        + `<td class="num">${s ? qty(s.done) : "-"}</td>`
        + `<td class="num">${s ? qty(s.still_to_make) : "-"}</td>`;
      return picked
        ? `<tr class="ao-picked">${cells}<td>you picked this</td></tr>`
        : `<tr class="ao-other" data-so="${escapeHtml(e.so_no)}" title="Switch to this order">`
          + `${cells}<td class="ao-switch">use this one</td></tr>`;
    }).join("");
    club = `<div class="ao-club">
        <div class="ao-warn">This part is on ${others.length} open orders. Check you have the right one.</div>
        <table><thead><tr><th>SO No</th><th>Due</th><th class="num">Ordered</th>
          <th class="num">Done</th><th class="num">Still to make</th><th></th></tr></thead>
          <tbody>${rows}</tbody></table>
      </div>`;
  }

  // "Still to make" is what the order owes at this step. "You can enter up to" is a
  // different number: what the step before this one has actually cleared. It is shown
  // only when it is lower, so it never states the obvious — and on the first step,
  // where nothing upstream exists, the limit is the order's own total instead.
  let capLine = "";
  if (step.can_enter_now < step.still_to_make) {
    const why = step.cleared_before == null
      ? `this order is for ${qty(entry.ordered)} pieces in total, and `
        + `${qty(entry.ordered - step.can_enter_now)} are already recorded at this step`
      : `only ${qty(step.cleared_before)} pieces have cleared the step before this one`;
    capLine = `<div class="ao-cap">You can enter up to <b>${qty(step.can_enter_now)}</b> today`
      + `<span class="ao-why">${why}</span></div>`;
  }

  mount.innerHTML = club + `
    <div class="ao-block">
      <div class="ao-head">${escapeHtml(entry.so_no)} &middot; ${escapeHtml(entry.item_code)}
        &middot; ${escapeHtml(step.process)}
        <span class="ao-due">due ${escapeHtml(isoToDdmmyyyy(entry.delivery_date))}</span></div>
      <div class="ao-line"><span>Ordered</span><b>${qty(entry.ordered)}</b></div>
      <div class="ao-line"><span>Done at this step</span><b>${qty(step.done)}</b></div>
      <div class="ao-line ao-main"><span>Still to make</span><b>${qty(step.still_to_make)}</b></div>
      ${capLine}
    </div>`;

  // Clicking another order's row switches the form to it: the whole Orders-tab trip
  // in one click.
  mount.querySelectorAll("tr.ao-other").forEach((tr) => {
    tr.onclick = () => {
      $("a-so").value = tr.getAttribute("data-so");
      fillItemFromSO();
      if ($("a-item").value !== item) { $("a-item").value = item; fillItemMeta(); }
      $("a-process").value = proc;
      renderOutstanding();
    };
  });
}

// Returns null when there is nothing to say, else {picked, pickedStep, matches}.
// Fires only when the typed quantity does NOT fit the picked order but EXACTLY
// finishes another open order for the same part (the owner's 2026-08-28 case). A
// partial punch matches nothing and stays silent on purpose: warning on a perfectly
// normal entry would train the floor to click through the warnings that matter.
function quantityFitsAnotherSo(typed, pickedSo, itemCode, processName) {
  if (!(typed > 0)) return null;
  const others = sosForItem(itemCode);
  if (others.length < 2) return null;
  const pickedEntry = progressEntry(pickedSo, itemCode);
  const pickedStep = stepOf(pickedEntry, processName);
  if (!pickedStep) return null;
  if (typed === pickedStep.still_to_make) return null;   // fits the one he picked
  const matches = others.filter((e) => {
    if (e.so_no === pickedSo) return false;
    const s = stepOf(e, processName);
    return s && typed === s.still_to_make;
  });
  if (!matches.length) return null;
  return { picked: pickedEntry, pickedStep: pickedStep, matches: matches };
}

// Three-way confirm. Resolves "switch" (re-point to the single matching order and
// save), "save" (save exactly as typed) or "cancel". With several matches there is
// no single right answer, so no switch button is offered.
function confirmWrongSo(check, typed, processName) {
  return new Promise((resolve) => {
    const one = check.matches.length === 1 ? check.matches[0] : null;
    const names = check.matches.map((m) => m.so_no).join(", ");
    const ov = document.createElement("div");
    ov.className = "modal-overlay";
    ov.innerHTML = `
      <div class="modal">
        <h3>Check this before saving</h3>
        <p>You entered <b>${qty(typed)}</b> pieces against
           <b>${escapeHtml(check.picked.so_no)}</b>, which still needs
           <b>${qty(check.pickedStep.still_to_make)}</b> at
           ${escapeHtml(processName)}.</p>
        <p>${qty(typed)} is exactly what <b>${escapeHtml(names)}</b> still
           needs${one ? " (due " + escapeHtml(isoToDdmmyyyy(one.delivery_date)) + ")" : ""}.</p>
        <div class="modal-actions">
          <button id="ws-cancel">Cancel</button>
          <button id="ws-save">Save as ${escapeHtml(check.picked.so_no)}</button>
          ${one ? `<button id="ws-switch" class="primary">Switch to ${escapeHtml(one.so_no)} and save</button>` : ""}
        </div>
      </div>`;
    document.body.appendChild(ov);
    const done = (v) => { ov.remove(); resolve(v); };
    ov.querySelector("#ws-cancel").onclick = () => done("cancel");
    ov.querySelector("#ws-save").onclick = () => done("save");
    if (one) ov.querySelector("#ws-switch").onclick = () => done("switch");
  });
}

// True if an identical entry (same date / SO / item / process / produced / rejected)
// is already on record — used to warn before saving an accidental duplicate.
function isoToDdmmyyyy(iso) {            // "2025-08-01" -> "01-08-2025" (display format)
  const p = String(iso).split("-");
  return p.length === 3 ? `${p[2]}-${p[1]}-${p[0]}` : String(iso);
}
function actualIsDuplicate(body) {
  const t = currentTrace && currentTrace.rule7 && currentTrace.rule7.output;
  if (!t || !t.rows || !t.rows.length) return false;
  const ix = (n) => t.columns.indexOf(n);
  const [di, si, ii, pi, qp, qr] =
    ["Date", "SO No", "Item Code", "Process", "Qty Produced", "Qty Rejected"].map(ix);
  const dateCell = isoToDdmmyyyy(body.entry_date);   // stored Date column is DD-MM-YYYY
  return t.rows.some((r) =>
    String(r[di]) === dateCell && String(r[si]) === String(body.so_no) &&
    String(r[ii]) === String(body.item_code) && String(r[pi]) === String(body.process) &&
    Number(r[qp]) === Number(body.qty_produced) && Number(r[qr]) === Number(body.qty_rejected));
}

async function wireActualsForm() {
  ITEMS = null;                 // refetch so the SO dropdown reflects the latest orders
  await ensureItems();
  fillShiftDropdown();
  fillSoDropdown();
  await fillOperatorDropdown();
  $("a-so").addEventListener("change", () => { fillItemFromSO(); fillAnalysisFields(); renderOutstanding(); });
  $("a-item").addEventListener("change", () => { fillItemMeta(); fillAnalysisFields(); renderOutstanding(); });
  $("a-process").addEventListener("change", () => { fillAnalysisFields(); renderOutstanding(); });
  $("a-machine").addEventListener("change", fillStdSetup);
  $("a-shift").addEventListener("change", fillShiftMinutes);
  fillItemMeta();
  fillAnalysisFields();
  fillShiftMinutes();
  renderOutstanding();
  // The native date picker shows the browser locale (MM/DD/YYYY on US machines);
  // echo the chosen date in DD-MM-YYYY so it always matches the rest of the app.
  const dateEcho = () => {
    const e = $("a-date-echo"), v = $("a-date") && $("a-date").value;
    if (e) e.textContent = v ? "= " + isoToDdmmyyyy(v) : "";
  };
  dateEcho();
  $("a-date").addEventListener("change", dateEcho);
  $("a-date").addEventListener("input", dateEcho);

  // Standalone "Mark this SO+item complete" (owner, 2026-07-28): needs ONLY the SO No +
  // Item Code — no operator, no punch. Archives the order; its recorded production stays
  // for reports. Like Save, it does NOT re-plan (only "Done entering" does).
  const mc = $("a-mark-complete");
  if (mc) mc.onclick = async () => {
    const so = $("a-so").value.trim(), item = $("a-item").value.trim();
    if (!so || !item) {
      setStatus("⚠ Pick the SO No and Item Code, then Mark complete.", true);
      $(!so ? "a-so" : "a-item").focus();
      return;
    }
    if (!confirm(`Mark ${so} / ${item} complete and archive it?\nIt will move out of the daily list. What you already entered for it is kept.`)) return;
    mc.disabled = true; setStatus("Marking complete…");
    try {
      const res = await fetch("/orders/complete", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ so_no: so, item_code: item }),
      });
      if (!res.ok) { setStatus("Mark complete failed: " + (await res.text()), true); mc.disabled = false; return; }
      // Refresh the order list (the archived line drops off) — do NOT null it, or the
      // Daily Entry form would treat it as "no orders" and blank out (regression, 2026-07-28).
      try { currentOrders = (await (await fetch("/orders")).json()).orders; } catch (e) { /* keep existing */ }
      setStatus(`✓ ${so} / ${item} marked complete. Click "Done entering: update plan" to update the schedule.`);
      renderTab("rule7");     // reload the SO/Item pickers (the archived order drops off) — no re-plan
    } catch (e) { setStatus("Mark complete error: " + e.message, true); mc.disabled = false; }
  };

  $("a-save").onclick = async () => {
    const btn = $("a-save");
    const num = (id) => Number($(id).value) || 0;
    const body = {
      entry_date: $("a-date").value, shift: $("a-shift").value,
      so_no: $("a-so").value.trim(), item_code: $("a-item").value.trim(),
      item_name: $("a-itemname").value, process: $("a-process").value,
      operator: $("a-operator").value.trim(),
      qty_produced: num("a-prod"), qty_rejected: num("a-rej"),
      actual_setup_min: num("a-setup"), no_power_min: num("a-nopower"),
      no_operator_min: num("a-noop"), tool_problem_min: num("a-tool"),
      machine_breakdown_min: num("a-mbd"), no_load_min: num("a-noload"),
      other_work_min: num("a-other"), remarks: $("a-remarks").value,
      machine: $("a-machine").value, shift_minutes: num("a-mins"),
      std_setup_min: num("a-stdsetup"),
    };
    // Outsourced (OS) steps run off-site — no in-house operator runs them — so the
    // operator is NOT required for them (owner rule, 2026-07-26). Every other step
    // still requires one. The server enforces the same rule; this is the UX mirror.
    const _meta = ITEMS && ITEMS.items ? ITEMS.items[body.item_code] : null;
    const _osStep = !!(_meta && _meta.os_processes && _meta.os_processes.includes(body.process));
    const _needOperator = !_osStep;
    if ((_needOperator && !body.operator) || !body.so_no || !body.item_code) {
      setStatus("⚠ Select SO No, Item Code" + (_needOperator ? ", and Operator" : "") + " before saving.", true);
      $(!body.so_no ? "a-so" : !body.item_code ? "a-item" : "a-operator").focus();
      return;
    }
    // Quantity/downtime fields carry min="0" but Save is a plain button (not a
    // form submit), so the browser never enforces it — check for negatives here.
    const negFields = [
      ["a-prod", "Qty Produced"], ["a-rej", "Qty Rejected"], ["a-setup", "Actual Setting Time"],
      ["a-mins", "Minutes Available in Shift"], ["a-stdsetup", "Standard Setting Time"],
      ["a-nopower", "No Power"], ["a-noop", "No Operator"], ["a-tool", "Tool Problem"],
      ["a-mbd", "Machine Breakdown"], ["a-noload", "No Load"], ["a-other", "Other Work"],
    ].filter(([id]) => Number($(id).value) < 0);
    if (negFields.length) {
      setStatus("⚠ " + negFields.map((f) => f[1]).join(", ") + " cannot be negative.", true);
      return;
    }
    // Wrong-SO guard (2026-08-28): the typed quantity does not fit the picked order
    // but exactly finishes another open order for the same part. Never blocks, since
    // the operator is the one who can see the parts. "Switch and save" re-points the
    // entry in one action rather than leaving a half-switched form on screen, which
    // would be its own new way to get this wrong.
    const _wrongSo = quantityFitsAnotherSo(
      body.qty_produced, body.so_no, body.item_code, body.process);
    if (_wrongSo) {
      const choice = await confirmWrongSo(_wrongSo, body.qty_produced, body.process);
      if (choice === "cancel") return;
      if (choice === "switch") {
        body.so_no = _wrongSo.matches[0].so_no;
        $("a-so").value = body.so_no;      // keep the form honest about what was saved
        // Setting .value fires no change event, so the panel would keep describing
        // the order we just switched away from -- and the save below can still fail
        // (e.g. the server's precedence cap), leaving that stale panel on screen.
        renderOutstanding();
      }
    }
    // Guard against re-saving the exact same entry (the #1 cause of duplicates).
    if (actualIsDuplicate(body) && !confirm(
        `An identical entry is already saved (SO ${body.so_no}, ${body.process || "-"}, `
        + `${body.qty_produced} produced on ${body.entry_date}). Save another?`)) {
      return;
    }
    // Immediate feedback so you know the click registered.
    const label = btn.textContent;
    btn.disabled = true; btn.textContent = "Saving…";
    setStatus("Saving…");
    try {
      const res = await fetch("/actuals", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      });
      if (!res.ok) {
        setStatus("Save failed: " + (await res.text()), true);
        btn.disabled = false; btn.textContent = label; return;
      }
      const d = await res.json();
      // SAVE IS INSTANT — no re-plan here (owner rule, 2026-07-26). Re-planning the whole
      // schedule is slow, and the owner wants that to happen ONLY on "Done entering —
      // update plan", not on every punch. Update the Daily Entry saved-entries list +
      // rollup DIRECTLY from the /actuals response (the same no-re-plan pattern the
      // rollback handler uses), so the punch shows immediately without the pause.
      if (currentTrace && currentTrace.rule7) {
        currentTrace.rule7.output = d.actuals;
        currentTrace.rule7.actuals_ids = d.actuals_ids;
        currentTrace.rule7.tables = [{
          title: "Per item code: output & downtime rollup (minutes summed across entries)",
          table: d.by_item,
        }];
      }
      const doneHint = ' Click "Done entering: update plan" when you have finished for the day.';
      setStatus("✓ Saved." + doneHint);
      renderTab("rule7");   // instant: fresh blank form + updated saved-entries list
    } catch (e) {
      setStatus("Save error: " + e.message, true); btn.disabled = false; btn.textContent = label;
    }
  };
  // "Done entering — update plan": re-optimizes the job order from the day's
  // feedback (both roles), waits for the contest, then refreshes the whole plan.
  const doneBtn = $("optimize-done");
  if (doneBtn) doneBtn.onclick = doneOptimize;
}

// Capture-actuals table with a per-row Rollback button (uses the parallel ids).
function actualsOutputHtml(table, ids) {
  if (!table || !table.columns || !table.columns.length) return '<div class="empty">No entries</div>';
  // Rollback is the FIRST column so it's always visible (the table is wide).
  let h = '<div class="table-wrap"><table><thead><tr><th>Rollback</th>';
  table.columns.forEach((c) => (h += `<th>${escapeHtml(c)}</th>`));
  h += "</tr></thead><tbody>";
  table.rows.forEach((row, i) => {
    const id = ids && ids[i] ? ids[i] : "";
    h += "<tr>";
    h += id
      ? `<td><button class="rollback-btn danger" data-id="${escapeHtml(id)}" title="Undo this entry">Undo</button></td>`
      : "<td></td>";
    row.forEach((cell) => (h += `<td>${cell === null || cell === undefined ? "" : escapeHtml(String(cell))}</td>`));
    h += "</tr>";
  });
  return h + "</tbody></table></div>";
}

// Roll back one saved actual: delete it and return that order to normal.
function wireRollback() {
  document.querySelectorAll(".rollback-btn").forEach((b) => {
    b.onclick = async () => {
      const id = b.getAttribute("data-id");
      if (!id) return;
      if (!confirm("Undo this entry? It will be deleted for good. If this entry is the one that marked the order complete, the order will open again.")) return;
      b.disabled = true; setStatus("Rolling back…");
      try {
        const res = await fetch("/actuals/rollback", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ id }),
        });
        if (!res.ok) { setStatus("Could not undo this entry: " + (await res.text()), true); b.disabled = false; return; }
        const d = await res.json();
        if (currentTrace && currentTrace.rule7) {
          currentTrace.rule7.output = d.actuals;
          currentTrace.rule7.actuals_ids = d.actuals_ids;
          currentTrace.rule7.tables = [{
            title: "Per item code: output & downtime rollup (minutes summed across entries)",
            table: d.by_item,
          }];
        }
        if (d.orders) currentOrders = d.orders;
        setStatus("✓ Entry undone." + (d.uncompleted_order ? " Order reopened." : "") + " Updating the plan…");
        renderTab("rule7");
        await runPlan(false);                    // refreshes currentTrace/gantt/orders/report
        setStatus("✓ Entry undone." + (d.uncompleted_order ? " Order reopened." : "") + " Plan updated.");
      } catch (e) { setStatus("Could not undo this entry: " + e.message, true); b.disabled = false; }
    };
  });
}

function tableHtml(table, withClasses) {
  if (!table || !table.columns || table.columns.length === 0) return '<div class="empty">No rows</div>';
  let h = '<div class="table-wrap"><table><thead><tr>';
  table.columns.forEach((c) => (h += `<th>${escapeHtml(c)}</th>`));
  h += "</tr></thead><tbody>";
  table.rows.forEach((row) => {
    h += "<tr>";
    row.forEach((cell) => {
      let cls = "";
      if (withClasses && String(cell).includes("PENDING")) cls = ' class="pill-pending"';
      h += `<td${cls}>${cell === null || cell === undefined ? "" : escapeHtml(String(cell))}</td>`;
    });
    h += "</tr>";
  });
  return h + "</tbody></table></div>";
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// ---- Production analysis (Settings-area block; both roles, pure reporting,
// never touches the plan). GET /production-analysis for the on-screen preview,
// GET /production-analysis.xlsx for the download; both open to either role. ----
function paDefaultMonth() {
  // Current calendar month, "YYYY-MM" (the value a <input type="month"> wants).
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
}

function paYearMonth() {
  const el = $("pa-month");
  const v = el && el.value;
  if (!v) return null;
  const [y, m] = v.split("-").map(Number);
  return { year: y, month: m };
}

async function previewProductionAnalysis() {
  const ym = paYearMonth();
  const el = $("pa-table");
  if (!ym) { setStatus("Pick a month first.", true); return; }
  try {
    const res = await fetch(`/production-analysis?year=${ym.year}&month=${ym.month}`);
    const body = await res.json().catch(() => ({}));
    if (!res.ok) { setStatus("Production analysis error: " + (body.detail || res.status), true); return; }
    if (!el) return;
    if (!body.entries || !body.entries.rows || body.entries.rows.length === 0) {
      el.innerHTML = '<div class="empty">No entries this month. The report starts on '
        + escapeHtml(isoToDdmmyyyy(body.starts || "")) + '.</div>'; return;
    }
    const pct = new Set(["Overall Productivity", "Operator efficiency"]);
    const cell = (c, v) => (v === null || v === undefined || v === "" ? (c === "Note" ? "" : "-")
      : pct.has(c) ? v + "%" : v);
    const table = (t) => tableHtml({ columns: t.columns, rows: t.rows.map((r) => t.columns.map((c) => cell(c, r[c]))) });
    // The month per operator is the report's goal, so it comes first and open;
    // the shift and entry tables are there to check how a figure was reached.
    el.innerHTML =
      `<h3>Operator efficiency for the month</h3>${table(body.operators)}`
      + `<details><summary>Each operator's shifts, day by day (${body.shifts.rows.length})</summary>${table(body.shifts)}</details>`
      + `<details><summary>Every Daily Entry line (${body.entries.rows.length})</summary>${table(body.entries)}</details>`;
  } catch (e) { setStatus("Production analysis error: " + e.message, true); }
}

function downloadProductionAnalysis() {
  const ym = paYearMonth();
  if (!ym) { setStatus("Pick a month first.", true); return; }
  window.location.href = `/production-analysis.xlsx?year=${ym.year}&month=${ym.month}`;
}

// ---- Operator absences (Settings-area block; list is visible to both roles,
// add/remove controls are admin-only via CSS). GET /absences is role-open. ----
function renderAbsenceList(absences) {
  const ul = $("absence-list");
  if (!ul) return;
  if (!absences || absences.length === 0) {
    ul.innerHTML = '<li class="muted">No operators currently marked absent.</li>';
    return;
  }
  ul.innerHTML = absences.map((a) => `
    <li>
      <span>${escapeHtml(a.operator)}: ${isoToDdmmyyyy(a.from_date)} to ${isoToDdmmyyyy(a.to_date)}</span>
      <button type="button" class="ghost-btn absence-remove admin-only" data-id="${escapeHtml(a.id)}">✕</button>
    </li>`).join("");
  ul.querySelectorAll(".absence-remove").forEach((btn) => {
    btn.onclick = () => removeAbsence(btn.dataset.id);
  });
}

async function loadAbsences() {
  try {
    const res = await fetch("/absences");
    if (!res.ok) return;
    const data = await res.json();
    const sel = $("absence-operator");
    if (sel) {
      const prev = sel.value;
      sel.innerHTML = (data.operators || []).map((o) => `<option value="${escapeHtml(o)}">${escapeHtml(o)}</option>`).join("");
      if (prev && (data.operators || []).includes(prev)) sel.value = prev;
    }
    renderAbsenceList(data.absences || []);
  } catch (e) { /* the list is a convenience view — a fetch hiccup shouldn't block the page */ }
}

async function addAbsence() {
  const op = $("absence-operator"), from = $("absence-from"), to = $("absence-to");
  if (!op || !op.value) { setStatus("Pick an operator to mark absent.", true); return; }
  if (!from.value || !to.value) { setStatus("Pick both absence dates.", true); return; }
  if (new Date(to.value) < new Date(from.value)) {
    setStatus("'To' date must be on or after 'From' date.", true);
    return;
  }
  try {
    const res = await fetch("/absences", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ operator: op.value, from_date: from.value, to_date: to.value }),
    });
    if (!res.ok) { setStatus("Mark absent failed: " + (await res.text()), true); return; }
    setStatus(`Marked ${op.value} absent.`);
    from.value = ""; to.value = "";
    await loadAbsences();
    await runPlan(false);
  } catch (e) { setStatus("Mark absent error: " + e.message, true); }
}

async function removeAbsence(id) {
  if (!window.confirm("Remove this absence? The operator will be treated as available for scheduling again.")) return;
  try {
    const res = await fetch(`/absences/${encodeURIComponent(id)}`, { method: "DELETE" });
    if (!res.ok) { setStatus("Remove absence failed: " + (await res.text()), true); return; }
    setStatus("Absence removed.");
    await loadAbsences();
    await runPlan(false);
  } catch (e) { setStatus("Remove absence error: " + e.message, true); }
}

// ---- Machine maintenance (Settings-area block; the list is visible to both
// roles, add/remove controls are admin-only via CSS and the server 403s them). ----
function renderMachineDowntimeList(rows) {
  const ul = $("downtime-list");
  if (!ul) return;
  if (!rows || rows.length === 0) {
    ul.innerHTML = '<li class="muted">No machines are marked out of service.</li>';
    return;
  }
  ul.innerHTML = rows.map((d) => `
    <li>
      <span>${escapeHtml(d.machine)}: ${isoToDdmmyyyy(d.from_date)} to ${isoToDdmmyyyy(d.to_date)}`
      + `${d.reason ? " (" + escapeHtml(d.reason) + ")" : ""}</span>
      <button type="button" class="ghost-btn downtime-remove admin-only" data-id="${escapeHtml(d.id)}">✕</button>
    </li>`).join("");
  ul.querySelectorAll(".downtime-remove").forEach((btn) => {
    btn.onclick = () => removeMachineDowntime(btn.dataset.id);
  });
}

async function loadMachineDowntime() {
  try {
    const res = await fetch("/machine-downtime");
    if (!res.ok) return;
    const data = await res.json();
    const sel = $("downtime-machine");
    if (sel) {
      const prev = sel.value;
      // Grouped by machine type, the same shape the operator machine picker uses.
      const groups = new Map();
      (data.machines || []).forEach((mo) => {
        const label = mo.provisional ? "Not in Machine master yet" : (mo.type || "Other");
        if (!groups.has(label)) groups.set(label, []);
        groups.get(label).push(mo);
      });
      sel.innerHTML = Array.from(groups).map(([label, rows]) =>
        `<optgroup label="${escapeHtml(label)}">`
        + rows.map((mo) => `<option value="${escapeHtml(mo.id)}">${escapeHtml(mo.name)}</option>`).join("")
        + `</optgroup>`).join("");
      if (prev) sel.value = prev;
    }
    renderMachineDowntimeList(data.downtime || []);
  } catch (e) { /* a convenience view — a fetch hiccup shouldn't block the page */ }
}

async function addMachineDowntime() {
  const mac = $("downtime-machine"), from = $("downtime-from"),
        to = $("downtime-to"), why = $("downtime-reason");
  if (!mac || !mac.value) { setStatus("Pick a machine to mark out of service.", true); return; }
  if (!from.value || !to.value) { setStatus("Pick both maintenance dates.", true); return; }
  if (new Date(to.value) < new Date(from.value)) {
    setStatus("'To' date must be on or after 'From' date.", true);
    return;
  }
  try {
    const res = await fetch("/machine-downtime", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ machine: mac.value, from_date: from.value,
                             to_date: to.value, reason: why ? why.value : "" }),
    });
    if (!res.ok) { setStatus("Could not mark it out of service: " + (await res.text()), true); return; }
    setStatus(`${mac.value} marked out of service.`);
    from.value = ""; to.value = ""; if (why) why.value = "";
    await loadMachineDowntime();
    await runPlan(false);
  } catch (e) { setStatus("Maintenance error: " + e.message, true); }
}

async function removeMachineDowntime(id) {
  if (!window.confirm("Remove this maintenance break? The machine will be planned as available again.")) return;
  try {
    const res = await fetch(`/machine-downtime/${encodeURIComponent(id)}`, { method: "DELETE" });
    if (!res.ok) { setStatus("Could not remove it: " + (await res.text()), true); return; }
    setStatus("Maintenance break removed.");
    await loadMachineDowntime();
    await runPlan(false);
  } catch (e) { setStatus("Maintenance error: " + e.message, true); }
}

// ===== Machines and holidays =====
// Machines and the holiday list live in the app (2026-10-05, shop masters stage 2).
// Each write is one request and one re-plan; the user role sees both cards read-only
// (the server refuses every write from it anyway). Every string from the server goes
// through escapeHtml or textContent.
let shopMachines = { machines: [], types: [] };

function machineHoursText(h) {
  if (h === 19.5) return "2 shifts (19.5 h)";
  if (h === 9.5) return "1 shift (9.5 h)";
  if (h === null || h === undefined) return "2 shifts (not set)";
  return `${h} h a day`;
}

// "item X step Y", "operator Z", ... -> "12 item steps, 2 operators" for the table cell;
// the full list sits in the cell's tooltip.
function machineUsedText(usedBy) {
  if (!usedBy || !usedBy.length) return "Not used";
  const kinds = [["item ", "item step", "item steps"], ["operator ", "operator", "operators"],
                 ["a maintenance break", "maintenance break", "maintenance breaks"],
                 ["work in progress", "job in progress", "jobs in progress"]];
  const parts = [];
  let counted = 0;
  kinds.forEach(([prefix, one, many]) => {
    const n = usedBy.filter((u) => String(u).startsWith(prefix)).length;
    counted += n;
    if (n) parts.push(`${n} ${n === 1 ? one : many}`);
  });
  if (usedBy.length > counted) parts.push(`${usedBy.length - counted} other`);
  return parts.join(", ");
}

async function shopWrite(url, method, body, okMsg, replan = true) {
  const isMachine = url.startsWith("/machines");
  try {
    const res = await fetch(url, { method, headers: { "Content-Type": "application/json" },
                                   body: JSON.stringify(body) });
    if (!res.ok) {
      let msg = await res.text();
      try { const d = JSON.parse(msg).detail; if (typeof d === "string") msg = d; } catch (e) { /* plain text */ }
      setStatus(msg || "Could not save.", true);
      // Put the screen back to what is really stored (a refused edit must not stay shown).
      if (isMachine) await loadMachines(); else await loadHolidays();
      return false;
    }
    setStatus(okMsg);
    if (isMachine) {
      // Every other picker that lists machines reads the new list.
      imData = null;
      await Promise.all([loadMachines(), loadOperators(), loadMachineDowntime()]);
    } else {
      await loadHolidays();
    }
    // A rate has no plan effect (it is not in the plan's fingerprint): no re-plan.
    if (replan) await runPlan(false);
    return true;
  } catch (e) {
    setStatus("Could not save: " + e.message, true);
    return false;
  }
}

async function loadMachines() {
  try {
    const res = await fetch("/machines");
    if (!res.ok) return;
    shopMachines = await res.json();
    renderMachines();
  } catch (e) { /* a convenience view; a fetch hiccup should not block the page */ }
}

function renderMachines() {
  const isAdmin = currentRole === "admin";
  const tbody = document.querySelector("#machines-table tbody");
  if (!tbody) return;
  const types = shopMachines.types || [];
  const machines = shopMachines.machines || [];
  tbody.innerHTML = machines.map((m) => {
    const id = escapeHtml(m.id);
    const typeCell = isAdmin
      ? `<select class="mrow-type" data-id="${id}" aria-label="Type of ${escapeHtml(m.name)}">`
        + (types.includes(m.type) ? "" : `<option value="${escapeHtml(m.type)}" selected>${escapeHtml(m.type || "No type")}</option>`)
        + types.map((t) => `<option value="${escapeHtml(t)}"${t === m.type ? " selected" : ""}>${escapeHtml(t)}</option>`).join("")
        + `</select>`
      : escapeHtml(m.type || "No type");
    const standard = m.hours === 19.5 || m.hours === 9.5;
    const hoursCell = isAdmin
      ? `<select class="mrow-hours" data-id="${id}" aria-label="Working time of ${escapeHtml(m.name)}">`
        + (standard ? "" : `<option value="${escapeHtml(String(m.hours))}" selected>${escapeHtml(machineHoursText(m.hours))}</option>`)
        + [19.5, 9.5].map((h) => `<option value="${h}"${h === m.hours ? " selected" : ""}>${machineHoursText(h)}</option>`).join("")
        + `</select>`
      : escapeHtml(machineHoursText(m.hours));
    const rateCell = isAdmin
      ? `<td class="admin-only"><input type="number" class="mrow-rate" data-id="${id}" min="1" max="100000" step="any" value="${m.rate == null ? "" : escapeHtml(String(m.rate))}" placeholder="No rate" aria-label="Rate per hour in rupees for ${escapeHtml(m.name)}" /></td>`
      : "";
    const del = isAdmin
      ? `<td class="admin-only"><button type="button" class="ghost-btn small mrow-del" data-id="${id}" title="Remove ${escapeHtml(m.name)}">✕</button></td>`
      : "";
    const name = m.name && m.name.replace(/\s+/g, "").toUpperCase() !== String(m.id).toUpperCase() ? `${escapeHtml(m.id)} <span class="muted">${escapeHtml(m.name)}</span>` : escapeHtml(m.id);
    return `<tr><td>${name}</td><td>${typeCell}</td><td>${hoursCell}</td>${rateCell}`
      + `<td class="used" title="${escapeHtml((m.used_by || []).join("\n"))}">${escapeHtml(machineUsedText(m.used_by))}</td>${del}</tr>`;
  }).join("") || `<tr><td colspan="${isAdmin ? 6 : 4}" class="empty">No machines yet.${isAdmin ? " Add one below." : ""}</td></tr>`;
  const sel = $("machine-new-type");
  if (sel) {
    const prev = sel.value;
    sel.innerHTML = types.map((t) => `<option value="${escapeHtml(t)}">${escapeHtml(t)}</option>`).join("")
      + `<option value="__other">Other type...</option>`;
    if (prev) sel.value = prev;
    $("machine-new-type-other").hidden = sel.value !== "__other";
  }
  const add = $("machine-add");
  if (add) add.style.display = isAdmin ? "" : "none";
}

async function loadHolidays() {
  try {
    const res = await fetch("/holidays");
    if (!res.ok) return;
    const data = await res.json();
    $("weekly-off").textContent = data.weekly_off || "Thursday";
    const isAdmin = currentRole === "admin";
    const now = new Date();
    const today = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
    const tbody = document.querySelector("#holidays-table tbody");
    // Upcoming holidays first, soonest at the top; past ones after, greyed, most recent first.
    const all = data.holidays || [];
    const upcoming = all.filter((h) => h.date >= today).sort((a, b) => a.date.localeCompare(b.date));
    const past = all.filter((h) => h.date < today).sort((a, b) => b.date.localeCompare(a.date));
    tbody.innerHTML = upcoming.concat(past).map((h) =>
      `<tr class="${h.date < today ? "past" : ""}"><td>${escapeHtml(isoToDdmmyyyy(h.date))}</td>`
      + `<td>${escapeHtml(h.name || "")}</td>`
      + (isAdmin ? `<td class="admin-only"><button type="button" class="ghost-btn small hol-del" data-date="${escapeHtml(h.date)}" title="Remove">✕</button></td>` : "")
      + `</tr>`
    ).join("") || `<tr><td colspan="${isAdmin ? 3 : 2}" class="empty">No holidays entered.</td></tr>`;
    const add = $("holiday-add");
    if (add) add.style.display = isAdmin ? "" : "none";
  } catch (e) { /* a convenience view; a fetch hiccup should not block the page */ }
}

function wireShopMasters() {
  const mt = $("machines-table");
  if (!mt) return;
  mt.addEventListener("change", (e) => {
    const t = e.target;
    if (currentRole !== "admin") return;
    const m = (shopMachines.machines || []).find((x) => x.id === t.dataset.id);
    if (!m) return;
    const body = { id: m.id, type: m.type, hours: m.hours, version: m.version, rate: m.rate == null ? null : m.rate };
    if (t.classList.contains("mrow-type")) body.type = t.value;
    else if (t.classList.contains("mrow-hours")) body.hours = Number(t.value);
    else if (t.classList.contains("mrow-rate")) {
      body.rate = t.value.trim() === "" ? null : Number(t.value);
      shopWrite("/machines", "PUT", body, `Saved ${m.id}.`, false);
      return;
    }
    else return;
    shopWrite("/machines", "PUT", body, `Saved ${m.id}. Updating the plan.`);
  });
  mt.addEventListener("click", (e) => {
    const t = e.target.closest(".mrow-del");
    if (!t || currentRole !== "admin") return;
    if (!window.confirm(`Remove machine ${t.dataset.id}? The plan will no longer use it.`)) return;
    shopWrite("/machines/delete", "POST", { id: t.dataset.id }, `Removed ${t.dataset.id}. Updating the plan.`);
  });
  $("machine-new-type").addEventListener("change", (e) => {
    const other = $("machine-new-type-other");
    other.hidden = e.target.value !== "__other";
    if (!other.hidden) other.focus();
  });
  $("machine-add-btn").addEventListener("click", async () => {
    if (currentRole !== "admin") return;
    const id = $("machine-new-id").value.trim();
    const sel = $("machine-new-type").value;
    const type = sel === "__other" ? $("machine-new-type-other").value.trim() : sel;
    if (!id) { setStatus("Type the machine number first, for example CNC8.", true); $("machine-new-id").focus(); return; }
    if (!type) { setStatus("Pick the machine type, or type a new one.", true); return; }
    const ok = await shopWrite("/machines", "POST",
      { id, type, hours: Number($("machine-new-hours").value) },
      `Machine ${id} added. Updating the plan.`);
    if (ok) { $("machine-new-id").value = ""; $("machine-new-type-other").value = ""; }
  });
  $("holidays-table").addEventListener("click", (e) => {
    const t = e.target.closest(".hol-del");
    if (!t || currentRole !== "admin") return;
    if (!window.confirm(`Remove the holiday on ${isoToDdmmyyyy(t.dataset.date)}? The shop will be planned as open that day.`)) return;
    shopWrite("/holidays/delete", "POST", { date: t.dataset.date }, "Holiday removed. Updating the plan.");
  });
  $("holiday-add-btn").addEventListener("click", async () => {
    if (currentRole !== "admin") return;
    const date = $("holiday-new-date").value;
    const name = $("holiday-new-name").value.trim();
    if (!date) { setStatus("Pick the holiday date first.", true); return; }
    if (!name) { setStatus("Type a name for the holiday, for example Diwali.", true); return; }
    const ok = await shopWrite("/holidays", "POST", { date, name }, "Holiday added. Updating the plan.");
    if (ok) { $("holiday-new-date").value = ""; $("holiday-new-name").value = ""; }
  });
}
// ===== end Machines and holidays =====

// ---- Operators & shifts (Settings-area block). The list is visible to both
// roles, but rows render two different markups per role (rather than dual-DOM
// + CSS-hiding as the absence row's single delete button does): admins get
// editable inputs/select/checkbox/remove; users get plain text — same
// per-role conditional-render approach already used for the order book table
// (`renderOrders`'s `isAdmin` branch). Simplest fit here since every cell but
// the name needs an admin-only edit affordance, not just one trailing button. ----
// The machines an operator may be qualified for, straight off the Machine master's
// "Machine master" sheet (served read-only by GET /operators). Kept in module state
// so the picker and the add-operator row share one list.
let machineOptions = [];     // [{id, name, type, provisional}]
let operatorRows = [];       // last /operators rows — re-rendered locally as chips change
let newOpMachines = [];      // the Add-operator row's pending selection (canonical ids)

// Split an operator's stored machines string EXACTLY the way the LIVE engine does
// (ppc_engine/loaders/normalize.py `parse_machine_options`: split on "/" and ","
// only, then uppercase and drop whitespace). Mirroring it — rather than being more
// forgiving — is the whole point: a token this panel draws as "unknown" is exactly a
// token the scheduler cannot match to a machine. So a row broken by a typo (a full
// stop instead of a separator, say) shows up as a red chip instead of silently
// disqualifying that operator from every machine, which is what happens today.
function parseMachinesRaw(raw) {
  const out = [];
  String(raw || "").split(/[/,]/).forEach((tok) => {
    const id = tok.replace(/\s+/g, "").toUpperCase();
    if (!id || out.some((t) => t.id === id)) return;
    const known = machineOptions.find((mo) => mo.id === id);
    out.push({ id, name: known ? known.name : tok.trim(), known: !!known });
  });
  return out;
}

// Selected machines as chips. `editable` adds the ✕; unknown tokens are flagged
// rather than hidden or silently dropped — removing one is always a human's call.
function machineChipsHtml(tokens, rowId, editable, emptyMsg) {
  if (!tokens.length) return `<span class="mach-none">${escapeHtml(emptyMsg)}</span>`;
  return tokens.map((t) => {
    const x = editable
      ? `<button type="button" class="mach-x" data-id="${escapeHtml(rowId)}" ` +
        `data-token="${escapeHtml(t.id)}" title="Remove ${escapeHtml(t.name)}">✕</button>`
      : "";
    if (t.known) return `<span class="mach-chip">${escapeHtml(t.name)}${x}</span>`;
    return `<span class="mach-chip unknown" title="&quot;${escapeHtml(t.id)}&quot; is not a `
      + `machine in your Machine master, so the planner ignores it. This operator gets no `
      + `credit for it. Remove it and pick the real machines.">⚠ ${escapeHtml(t.id)}${x}</span>`;
  }).join("");
}

// The "+ Add machine" dropdown: every machine not already picked, grouped by the
// master's machine type, with any machine the routings use but Machine master does
// not list yet in a trailing group of its own.
function machineSelectHtml(selectedIds, cls, rowId) {
  if (!machineOptions.length) {
    return `<span class="mach-none">Add machines in Settings &gt; Machines</span>`;
  }
  const taken = new Set(selectedIds);
  const groups = new Map();       // insertion order = the API's (type, provisional) sort
  machineOptions.forEach((mo) => {
    if (taken.has(mo.id)) return;
    const label = mo.provisional ? "Not in Machine master yet" : (mo.type || "Other");
    if (!groups.has(label)) groups.set(label, []);
    groups.get(label).push(mo);
  });
  if (!groups.size) return `<span class="mach-none">All machines selected</span>`;
  const opts = Array.from(groups).map(([label, rows]) =>
    `<optgroup label="${escapeHtml(label)}">` +
    rows.map((mo) => `<option value="${escapeHtml(mo.id)}">${escapeHtml(mo.name)}</option>`).join("") +
    `</optgroup>`).join("");
  return `<select class="${cls}" data-id="${escapeHtml(rowId)}">`
    + `<option value="">＋ Add machine</option>${opts}</select>`;
}

// Add/remove one machine on an existing operator. The row is updated in the local
// cache and the table re-rendered from it (a full reload would yank the dropdown out
// from under the click), the PATCH goes out immediately so an edit is never lost, and
// the re-plan is debounced so adding four machines costs one re-plan, not four.
function changeOperatorMachines(id, mutate) {
  const row = operatorRows.find((o) => o.id === id);
  if (!row) return;
  const next = [];
  mutate(parseMachinesRaw(row.machines_raw).map((t) => t.id))
    .forEach((x) => { if (x && !next.includes(x)) next.push(x); });
  row.machines_raw = next.join("/");   // "/" — the one separator both parsers agree on
  renderOperatorsTable(operatorRows);
  patchOperator(id, { machines_raw: row.machines_raw }, { reload: false, debounceReplan: true });
}

function wireMachinePicker(scope, onAdd, onRemove) {
  scope.querySelectorAll(".mach-add").forEach((sel) => {
    sel.addEventListener("change", () => { if (sel.value) onAdd(sel.dataset.id, sel.value); });
  });
  scope.querySelectorAll(".mach-x").forEach((btn) => {
    btn.onclick = () => onRemove(btn.dataset.id, btn.dataset.token);
  });
}

function renderOperatorsTable(operators) {
  const tbody = $("operators-tbody");
  if (!tbody) return;
  const isAdmin = currentRole === "admin";
  if (!operators || operators.length === 0) {
    const msg = isAdmin ? "No operators yet. Add one below." : "No operators yet.";
    tbody.innerHTML = `<tr><td colspan="${isAdmin ? 4 : 3}" class="empty">${msg}</td></tr>`;
    return;
  }
  tbody.innerHTML = operators.map((o) => {
    const id = escapeHtml(o.id);
    const tokens = parseMachinesRaw(o.machines_raw);
    if (!isAdmin) {
      const shiftLabel = o.shift ? escapeHtml(o.shift) : "Day (9–18)";
      return `<tr>
        <td>${escapeHtml(o.name)}</td>
        <td class="mach-cell">${machineChipsHtml(tokens, o.id, false, "No machines")}</td>
        <td>${shiftLabel}</td>
      </tr>`;
    }
    const shiftOpts = ["", "First shift", "Second shift"].map((v) =>
      `<option value="${escapeHtml(v)}"${o.shift === v ? " selected" : ""}>${v === "" ? "Day (9–18)" : escapeHtml(v)}</option>`
    ).join("");
    return `<tr data-id="${id}">
      <td>${escapeHtml(o.name)}</td>
      <td class="mach-cell">${machineChipsHtml(tokens, o.id, true, "No machines, so this operator is never scheduled")}`
      + `${machineSelectHtml(tokens.map((t) => t.id), "mach-add", o.id)}</td>
      <td><select class="op-shift" data-id="${id}">${shiftOpts}</select></td>
      <td class="admin-only"><button type="button" class="ghost-btn op-remove" data-id="${id}">✕</button></td>
    </tr>`;
  }).join("");
  if (isAdmin) {
    wireMachinePicker(tbody,
      (id, machineId) => changeOperatorMachines(id, (ids) => ids.concat([machineId])),
      (id, token) => changeOperatorMachines(id, (ids) => ids.filter((x) => x !== token)));
    tbody.querySelectorAll(".op-shift").forEach((sel) => {
      sel.addEventListener("change", () => patchOperator(sel.dataset.id, { shift: sel.value }));
    });
    tbody.querySelectorAll(".op-remove").forEach((btn) => {
      btn.onclick = () => removeOperator(btn.dataset.id);
    });
  }
}

async function loadOperators() {
  try {
    const res = await fetch("/operators");
    if (!res.ok) return;
    const data = await res.json();
    const header = $("operators-header");
    if (header) {
      header.textContent = "The shift you set here is used every week, until you change it.";
    }
    machineOptions = data.machines || [];      // set BEFORE rendering — the chips need it
    operatorRows = data.operators || [];
    renderOperatorsTable(operatorRows);
    renderNewOperatorMachines();
    renderStatusStrip();
  } catch (e) { /* the panel is a convenience view — a fetch hiccup shouldn't block the page */ }
}

// One re-plan after a burst of edits, not one per click.
let _replanTimer = null;
function replanSoon(delayMs) {
  if (_replanTimer) clearTimeout(_replanTimer);
  _replanTimer = setTimeout(() => { _replanTimer = null; runPlan(false); }, delayMs || 1200);
}

async function patchOperator(id, body, opts) {
  const { reload = true, debounceReplan = false } = opts || {};
  try {
    const res = await fetch(`/operators/${encodeURIComponent(id)}`, {
      method: "PATCH", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    // A failed PATCH always resyncs from the server, even when the caller rendered
    // the change optimistically — the screen must never keep an edit the store rejected.
    if (!res.ok) { setStatus("Update operator failed: " + (await res.text()), true); await loadOperators(); return; }
    setStatus("Operator updated.");
    if (reload) await loadOperators();
    if (debounceReplan) replanSoon();
    else await runPlan(false);
  } catch (e) { setStatus("Update operator error: " + e.message, true); await loadOperators(); }
}

// The Add-operator row's machine picker. Its selection lives in `newOpMachines`
// until the row is submitted, so nothing is stored for an operator who is never added.
function renderNewOperatorMachines() {
  const wrap = $("op-add-machines");
  if (!wrap) return;
  const tokens = newOpMachines.map((id) => {
    const mo = machineOptions.find((m) => m.id === id);
    return { id, name: mo ? mo.name : id, known: !!mo };
  });
  wrap.innerHTML = machineChipsHtml(tokens, "__new__", true, "")
    + machineSelectHtml(newOpMachines, "mach-add", "__new__");
  wireMachinePicker(wrap,
    (_id, machineId) => {
      if (!newOpMachines.includes(machineId)) newOpMachines.push(machineId);
      renderNewOperatorMachines();
    },
    (_id, token) => {
      newOpMachines = newOpMachines.filter((x) => x !== token);
      renderNewOperatorMachines();
    });
}

async function addOperator() {
  const name = $("op-add-name"), shift = $("op-add-shift");
  if (!name || !name.value.trim()) { setStatus("Enter an operator name.", true); return; }
  try {
    const res = await fetch("/operators", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        name: name.value.trim(),
        machines_raw: newOpMachines.join("/"),
        shift: shift ? shift.value : "",
      }),
    });
    if (!res.ok) { setStatus("Add operator failed: " + (await res.text()), true); return; }
    setStatus(`Added operator ${name.value.trim()}.`);
    name.value = ""; newOpMachines = []; if (shift) shift.value = "";
    await loadOperators();
    await runPlan(false);
  } catch (e) { setStatus("Add operator error: " + e.message, true); }
}

async function removeOperator(id) {
  if (!confirm("Remove this operator? Any absences recorded against them are kept but will show as unknown.")) return;
  try {
    const res = await fetch(`/operators/${encodeURIComponent(id)}`, { method: "DELETE" });
    if (!res.ok) { setStatus("Remove operator failed: " + (await res.text()), true); return; }
    setStatus("Operator removed.");
    await loadOperators();
    await runPlan(false);
  } catch (e) { setStatus("Remove operator error: " + e.message, true); }
}

// ===== Profit and Loss (admin only) =====
// Read-only. The server builds every figure; this only draws it. A missing figure is
// said so in words ("rate not set", "not punched"), never shown as 0.
let plOpen = new Set();     // "so\x1fitem" rows whose step breakdown is open

function plMoney(v) {
  if (v == null) return "rate not set";
  const n = Math.round(v);
  return (n < 0 ? "-" : "") + "\u20B9" + Math.abs(n).toLocaleString("en-IN");
}
// A cost summed from only the machines that have a rate: the number, and why it is short.
function plCost(v, partial, missing, noCycle) {
  if (!partial) return plMoney(v);
  const bits = [];
  if ((missing || []).length) bits.push("rate not set: " + missing.map(escapeHtml).join(", "));
  if ((noCycle || []).length) bits.push("no cycle time: " + noCycle.map(escapeHtml).join(", "));
  const why = "incomplete (" + bits.join("; ") + ")";
  return v == null ? why : plMoney(v) + ' <span class="muted">' + why + "</span>";
}
function plTot(v, f) { return v == null ? "-" : f(v); }
function plCount(n, word) { return n + " " + word + (n === 1 ? "" : "s"); }
function plHrs(v) { return v == null ? "not punched" : Number(v).toFixed(1); }
// Shift time with no work, setup or stoppage entered against it. Shown beside the cost,
// never added to it.
function plIdle(hrs, cost) {
  if (!hrs) return "0.0 hrs";
  return Number(hrs).toFixed(1) + " hrs" + (cost == null ? "" : '<br><span class="muted">' + plMoney(cost) + "</span>");
}
function plDiffCls(v) { return v != null && v > 0 ? ' style="color:var(--danger);font-weight:600"' : ""; }
function plPct(v) { return v == null ? "" : (v > 0 ? "+" : "") + v.toFixed(1) + "%"; }

// ---- The working behind each figure (owner, 2026-12-25). Every number here comes from
// the server; nothing is worked out in the browser. Costs are written from MINUTES
// (minutes / 60 x rate), because hours are rounded and would not check on a calculator.
function plNum(v) { return v == null ? "-" : Number(Number(v).toFixed(3)).toLocaleString("en-IN", { maximumFractionDigits: 3 }); }
function plPaise(v) { return "\u20B9" + Number(v).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
function plCostWorking(x) {
  if (x.minutes == null) return "no cycle time";
  if (x.rate == null) return "rate not set";
  return plNum(x.minutes) + " min \u00F7 60 \u00D7 \u20B9" + plNum(x.rate) + " = <b>" + plPaise(x.cost) + "</b>";
}
function plWorking(s, key) {
  const e = escapeHtml, wrap = ' style="white-space:normal"';
  let h = '<details data-k="' + e(key + "\x1f" + s.process) + '"><summary style="cursor:pointer">Show how ' + e(s.process) + " was worked out</summary>";
  h += "<p" + wrap + "><b>Planned</b> (fixed when the first entry was made)</p>";
  if (!s.plan_calc.length) h += "<p>This step was not in the plan.</p>";
  for (const p of s.plan_calc) {
    h += "<p" + wrap + ">" + e(p.machine) + ": " + plNum(p.pieces) + " pieces \u00D7 " + plNum(p.cycle) + " min = " + plNum(p.run_min) +
      " min, plus setting " + plNum(p.setup_min) + " min = " + plNum(p.minutes) + " min. Cost: " + plCostWorking(p) + "</p>";
  }
  h += "<p><b>Actual</b> (from Daily Entry)</p>";
  if (!s.entries.length) return h + "<p>No entry was made for this step.</p></details>";
  h += '<table><thead><tr><th>Date</th><th>Shift</th><th>Machine</th><th>Operator</th><th class="num">Pieces</th><th class="num">Cycle time (min)</th>' +
    '<th class="num">Pieces \u00D7 cycle</th><th class="num">+ Setting (min)</th><th class="num">= Work (min)</th><th class="num">Cost</th></tr></thead><tbody>';
  for (const x of s.entries) {
    h += "<tr><td>" + e(x.date) + "</td><td>" + e(x.shift) + "</td><td>" + e(x.machine) + "</td><td>" + e(x.operator) + '</td><td class="num">' + plNum(x.pieces) +
      '</td><td class="num">' + (x.cycle == null ? "no cycle time" : plNum(x.cycle)) + '</td><td class="num">' + plNum(x.run_min) + '</td><td class="num">' + plNum(x.setup_min) +
      '</td><td class="num">' + plNum(x.minutes) + '</td><td class="num">' + plCostWorking(x) + "</td></tr>";
  }
  if (s.actual_cost != null) h += '<tr style="font-weight:600"><td colspan="9">Actual cost of this step</td><td class="num">' + plPaise(s.actual_cost) + "</td></tr>";
  h += "</tbody></table><p" + wrap + "><b>Time not accounted for</b> (not in the cost). Left over = shift minutes, less stoppages, less all work entered on that machine in that shift. " +
    "When a machine had more than one entry in the shift, the time left over is shared between them by their work.</p>";
  h += '<table><thead><tr><th>Date</th><th>Shift</th><th>Machine</th><th class="num">Shift (min)</th><th class="num">\u2212 Stoppages</th><th class="num">\u2212 All work entered</th>' +
    '<th class="num">= Left over</th><th class="num">Entries in the shift</th><th class="num">Share of this entry</th></tr></thead><tbody>';
  for (const x of s.entries) {
    h += "<tr><td>" + e(x.date) + "</td><td>" + e(x.shift) + "</td><td>" + e(x.machine) + '</td><td class="num">' + plNum(x.shift_min) + '</td><td class="num">' + plNum(x.stoppage_min) +
      '</td><td class="num">' + plNum(x.shift_work_min) + '</td><td class="num">' + (x.left_min == null ? "not known" : plNum(x.left_min)) + '</td><td class="num">' + x.shift_entries +
      '</td><td class="num">' + (x.left_min == null ? "not known" : plNum(x.idle_min) + " min") + "</td></tr>";
  }
  return h + "</tbody></table></details>";
}

async function renderProfitLoss() {
  const mount = document.getElementById("pl-mount");
  if (!mount) return;
  let d;
  try {
    const res = await fetch("/profit-loss");
    if (!res.ok) { mount.innerHTML = '<p class="empty">Could not load Profit and Loss.</p>'; return; }
    d = await res.json();
  } catch (e) { mount.innerHTML = '<p class="empty">Could not load Profit and Loss.</p>'; return; }
  drawProfitLoss(mount, d);
}

// Draw only. Opening an order redraws from the report already loaded (the report takes
// seconds to build on the server); entering the tab loads it afresh.
function drawProfitLoss(mount, d) {
  const e = escapeHtml;
  const openSteps = new Set([...mount.querySelectorAll("details[open]")].map((x) => x.dataset.k));
  let h = "";
  if (!d.rows.length) {
    h += '<p class="empty">No finished orders to show yet.</p>';
  } else {
    h += '<div style="overflow-x:auto"><table><thead><tr><th>SO No</th><th>Item</th><th class="num">Qty</th><th>Completed on</th>' +
      '<th class="num">Planned hrs</th><th class="num">Planned cost</th><th class="num">Actual hrs</th>' +
      '<th class="num">Actual cost</th><th class="num">Difference</th><th class="num">Difference %</th><th class="num">Time not<br>accounted for</th></tr></thead><tbody>';
    for (const r of d.rows) {
      const key = r.so_no + "\x1f" + r.item_code;
      const none = r.steps.length > 0 && r.not_punched.length === r.steps.length;   // nothing punched at all
      const dash = "-";
      h += '<tr class="pl-row" data-k="' + e(key) + '" style="cursor:pointer">' +
        "<td>" + e(r.so_no) + '</td><td style="white-space:normal">' + e(r.item_code) + (r.item_name ? " " + e(r.item_name) : "") + "</td>" +
        '<td class="num">' + r.qty + "</td><td>" + e(r.completed_on) + "</td>" +
        '<td class="num">' + plHrs(r.planned_hours) + '</td><td class="num">' + plCost(r.planned_cost, r.planned_cost_partial, r.rates_missing) + "</td>" +
        '<td class="num">' + (none ? dash : plHrs(r.actual_hours)) + '</td><td class="num">' + (none ? dash : plCost(r.actual_cost, r.actual_cost_partial, r.rates_missing, r.no_cycle)) + "</td>" +
        '<td class="num"' + plDiffCls(r.diff_cost) + ">" + (none ? dash : (r.diff_cost == null ? "" : plMoney(r.diff_cost))) + "</td>" +
        '<td class="num"' + plDiffCls(r.diff_cost) + ">" + (none ? dash : plPct(r.diff_pct)) + "</td>" +
        '<td class="num">' + plIdle(r.idle_hours, r.idle_cost) + "</td></tr>";
      const notes = [];
      if (r.not_punched.length) notes.push("actual incomplete: " + r.not_punched.length + " step(s) not punched");
      if (notes.length) h += '<tr><td colspan="11" class="muted" style="padding-top:0">' + notes.join(" | ") + "</td></tr>";
      if (plOpen.has(key)) {
        h += '<tr><td colspan="11"><table><thead><tr><th>Step</th><th>Planned machine</th><th class="num">Planned hrs</th>' +
          '<th class="num">Planned cost</th><th>Actual machine</th><th class="num">Actual hrs</th><th class="num">Actual cost</th><th class="num">Time not<br>accounted for</th></tr></thead><tbody>';
        for (const s of r.steps) {
          const np = s.status === "not punched" || s.status === "no cycle time" ? s.status : "";
          h += "<tr><td>" + e(s.process) + "</td><td>" + e(s.planned_machine || "") + '</td><td class="num">' + plHrs(s.planned_hours) +
            '</td><td class="num">' + plMoney(s.planned_cost) + "</td><td>" + e((s.actual_machines || []).join(", ")) +
            '</td><td class="num">' + (np || plHrs(s.actual_hours)) +
            '</td><td class="num">' + (np || plMoney(s.actual_cost)) +
            '</td><td class="num">' + plIdle(s.idle_hours, null) + "</td></tr>";
          h += '<tr><td colspan="8">' + plWorking(s, key) + "</td></tr>";
        }
        h += "</tbody></table>";
        if (r.diff_cost != null) h += '<p style="white-space:normal">Difference = actual cost ' + plPaise(r.actual_cost) + " less planned cost " + plPaise(r.planned_cost) +
          " = " + (r.diff_cost < 0 ? "-" : "") + plPaise(Math.abs(r.diff_cost)) + " (" + plPct(r.diff_pct) + " of planned cost)</p>";
        if (r.overfull.length) h += '<p class="muted" style="white-space:normal">Check these entries. More work was entered than the shift can hold: ' +
          r.overfull.map(o => e(o.machine) + " on " + e(o.date) + ", " + e(o.shift) + " (" + o.work_min.toLocaleString("en-IN") +
            " minutes of work in a " + o.shift_min + " minute shift)").join("; ") + ".</p>";
        h += "</td></tr>";
      }
    }
    const t = d.totals;
    const hrs = (v) => Number(v).toFixed(1);
    h += '<tr style="font-weight:600"><td colspan="4">Totals (' + plCount(t.orders, "order") + ", " + t.incomplete + " incomplete)</td>" +
      '<td class="num">' + plTot(t.planned_hours, hrs) + '</td><td class="num">' + plTot(t.planned_cost, plMoney) + '</td>' +
      '<td class="num">' + plTot(t.actual_hours, hrs) + '</td><td class="num">' + plTot(t.actual_cost, plMoney) + '</td>' +
      '<td class="num"' + plDiffCls(t.diff_cost) + ">" + plTot(t.diff_cost, plMoney) + '</td><td class="num"' + plDiffCls(t.diff_cost) + ">" + plPct(t.diff_pct) + "</td>" +
      '<td class="num">' + (t.idle_hours == null ? "-" : plIdle(t.idle_hours, t.idle_cost)) + "</td></tr>";
    h += "</tbody></table></div>";
    h += '<p class="muted">Totals cover the ' + plCount(t.counted, "complete order") + " only.</p>";
  }
  if (d.not_shown.length) {
    h += '<p class="muted">Not shown:</p><ul>' + d.not_shown.map(n => "<li>" + e(n.so_no) + " " + e(n.item_code) + ": " + e(n.reason) + "</li>").join("") + "</ul>";
  }
  if (d.older_count > 0) h += '<p class="muted">' + plCount(d.older_count, "finished order") + " started before Profit and Loss began " + (d.older_count === 1 ? "is" : "are") + " not shown.</p>";
  mount.innerHTML = h;
  mount.querySelectorAll("tr.pl-row").forEach(tr => tr.addEventListener("click", () => {
    const k = tr.dataset.k;
    if (plOpen.has(k)) plOpen.delete(k); else plOpen.add(k);
    drawProfitLoss(mount, d);
  }));
  mount.querySelectorAll("details").forEach((x) => { x.open = openSteps.has(x.dataset.k); });
}
// ===== end Profit and Loss =====

// ===== Item Process Master =====
// Routings live in the app (2026-10-05), not the Excel. The server decides what kind
// each step is (it runs the planner's own classifier and returns `kind`), so this
// screen never re-derives it. Edits are made on a local copy of ONE item and sent
// with a single Save, which is one re-plan; Cancel throws the copy away.
let imData = null;          // last GET /item-master
let imSelected = null;      // item code shown on the right
let imDraft = null;         // {isNew, code, description, version, steps[]} while editing
let imLoading = null;

async function loadItemMaster() {
  if (imLoading) return imLoading;
  imLoading = (async () => {
    try {
      const res = await fetch("/item-master");
      if (!res.ok) { setStatus("Could not load the Item Process Master.", true); return; }
      imData = await res.json();
    } finally { imLoading = null; }
  })();
  return imLoading;
}

function imMachineName(id) {
  const m = (imData && imData.machines || []).find((x) => x.id === id);
  return m ? m.name : id;
}

function imTokens(raw) {
  const out = [];
  String(raw || "").split(/[/,]/).forEach((tok) => {
    const id = tok.replace(/\s+/g, "").toUpperCase();
    if (!id || id === "OS" || out.includes(id)) return;
    out.push(id);
  });
  return out;
}

function imKnown(id) {
  return (imData && imData.machines || []).some((m) => m.id === id && !m.provisional);
}

async function renderItemMaster() {
  if (currentRole !== "admin") return;   // admin only (2026-10-06); the server 403s anyway
  if (!imData) await loadItemMaster();
  if (!imData) return;
  const isAdmin = currentRole === "admin";
  const q = ($("im-search").value || "").trim().toLowerCase();
  const onlyNeeds = $("im-needs").checked;
  const items = imData.items.filter((it) =>
    (!q || it.code.toLowerCase().includes(q) || (it.description || "").toLowerCase().includes(q))
    && (!onlyNeeds || it.needs_machine));
  $("im-list").innerHTML = items.length ? items.map((it) =>
    `<li><button type="button" class="im-item${it.code === imSelected ? " active" : ""}" data-code="${escapeHtml(it.code)}">`
    + `<span class="im-code">${escapeHtml(it.code)}</span>`
    + `<span class="im-meta">${it.steps.length} step${it.steps.length === 1 ? "" : "s"}${it.needs_machine ? ' <span class="im-warn" title="A step has no machine">needs a machine</span>' : ""}</span>`
    + `<span class="im-desc">${escapeHtml(it.description || "")}</span></button></li>`).join("")
    : `<li class="empty">No items match.</li>`;
  $("im-new").style.display = isAdmin ? "" : "none";
  renderItemDetail();
}

function imStepRowView(s, factor) {
  const kindLabel = { machine: "Machine", outsourced: "Outsourced", dispatch: "Dispatch" }[s.kind];
  let cycle = "-";
  if (s.kind === "outsourced" && typeof s.cycle === "number") cycle = `${+(s.cycle / 60).toFixed(2)} h`;
  else if (s.kind === "machine" && s.cycle !== null && s.cycle !== "") cycle = `${escapeHtml(String(s.cycle))} min`;
  const chips = (raw) => imTokens(raw).map((id) => imKnown(id)
    ? `<span class="mach-chip">${escapeHtml(imMachineName(id))}</span>`
    : `<span class="mach-chip unknown" title="Not in your Machine master">⚠ ${escapeHtml(id)}</span>`).join("") || "";
  const planNote = s.machining && typeof s.cycle === "number"
    ? `<div class="im-note">Planned at ${+(s.cycle * factor).toFixed(2)} min (CNC/VMC +${Math.round((factor - 1) * 100)}%)</div>` : "";
  return `<td>${escapeHtml(kindLabel)}</td><td>${escapeHtml(s.name)}${planNote}</td><td>${cycle}</td>`
    + `<td>${s.kind === "machine" ? chips(s.allotted) : (s.kind === "outsourced" ? "Outsourced" : "Milestone")}</td>`
    + `<td>${s.kind === "machine" ? chips(s.suggested) : ""}</td>`;
}

function renderItemDetail() {
  const box = $("im-detail");
  if (imDraft) { renderItemEditor(); return; }
  const it = imData.items.find((x) => x.code === imSelected);
  if (!it) { box.innerHTML = `<p class="empty">Pick an item on the left.</p>`; return; }
  const isAdmin = currentRole === "admin";
  const used = it.open_orders.length ? `Used by ${it.open_orders.length} open order(s): ${escapeHtml(it.open_orders.join(", "))}` : "Not used by any open order.";
  box.innerHTML = `<div class="im-head"><div><h3>${escapeHtml(it.code)}</h3><div class="im-sub">${escapeHtml(it.description || "")}</div><div class="im-sub">${used}</div></div>`
    + (isAdmin ? `<div class="im-actions"><button type="button" class="primary" id="im-edit">Edit</button>`
      + `<button type="button" class="ghost-btn" id="im-delete">Delete item</button></div>` : "")
    + `</div><table class="im-steps"><thead><tr><th>#</th><th>Type</th><th>Process</th><th>Cycle</th><th>Allotted</th><th>Suggested</th></tr></thead><tbody>`
    + it.steps.map((s, i) => `<tr><td>${i + 1}</td>${imStepRowView(s, imData.planning_factor)}</tr>`).join("")
    + `</tbody></table>`;
}

function imBlankStep() { return { name: "", cycle: null, allotted: "", suggested: "", kind: "machine" }; }

function imStartEdit(it, isNew) {
  imDraft = { isNew, code: it.code, description: it.description || "", version: it.version,
              steps: it.steps.map((s) => ({ name: s.name, cycle: s.cycle, allotted: s.allotted,
                                            suggested: s.suggested, kind: s.kind })),
              dirty: isNew };
  renderItemDetail();
}

function imMachinePicker(i, field, raw) {
  const picked = imTokens(raw);
  const chips = picked.map((id) =>
    `<span class="mach-chip${imKnown(id) ? "" : " unknown"}">${imKnown(id) ? "" : "⚠ "}${escapeHtml(imMachineName(id))}`
    + `<button type="button" class="mach-x im-mx" data-i="${i}" data-f="${field}" data-id="${escapeHtml(id)}" title="Remove">✕</button></span>`).join("");
  const groups = new Map();
  (imData.machines || []).forEach((m) => {
    if (m.provisional || picked.includes(m.id)) return;
    const label = m.type || "Other";
    if (!groups.has(label)) groups.set(label, []);
    groups.get(label).push(m);
  });
  const opts = Array.from(groups).map(([label, rows]) => `<optgroup label="${escapeHtml(label)}">`
    + rows.map((m) => `<option value="${escapeHtml(m.id)}">${escapeHtml(m.name)}</option>`).join("") + `</optgroup>`).join("");
  return `<div class="mach-cell">${chips}<select class="im-madd" data-i="${i}" data-f="${field}"><option value="">+ add</option>${opts}</select></div>`;
}

function renderItemEditor() {
  const d = imDraft;
  const rows = d.steps.map((s, i) => {
    const cycleInput = s.kind === "dispatch" ? "-"
      : s.kind === "outsourced"
        ? `<input type="number" min="0" step="0.5" class="im-cyc" data-i="${i}" value="${typeof s.cycle === "number" ? +(s.cycle / 60).toFixed(2) : ""}"> h`
        : `<input type="number" min="0" step="0.01" class="im-cyc" data-i="${i}" value="${s.cycle === null || s.cycle === undefined ? "" : escapeHtml(String(s.cycle))}"> min`;
    return `<tr><td>${i + 1}</td>`
      + `<td><select class="im-kind" data-i="${i}">`
      + ["machine", "outsourced", "dispatch"].map((k) => `<option value="${k}"${s.kind === k ? " selected" : ""}>${{ machine: "Machine", outsourced: "Outsourced", dispatch: "Dispatch" }[k]}</option>`).join("")
      + `</select></td>`
      + `<td><input type="text" class="im-name" data-i="${i}" value="${escapeHtml(s.name)}" placeholder="Process name"></td>`
      + `<td class="im-cycell">${cycleInput}</td>`
      + `<td>${s.kind === "machine" ? imMachinePicker(i, "allotted", s.allotted) : ""}</td>`
      + `<td>${s.kind === "machine" ? imMachinePicker(i, "suggested", s.suggested) : ""}</td>`
      + `<td class="im-rowbtns"><button type="button" class="im-up" data-i="${i}" title="Move up"${i === 0 ? " disabled" : ""}>↑</button>`
      + `<button type="button" class="im-down" data-i="${i}" title="Move down"${i === d.steps.length - 1 ? " disabled" : ""}>↓</button>`
      + `<button type="button" class="im-ins" data-i="${i}" title="Insert a step below">+</button>`
      + `<button type="button" class="im-del" data-i="${i}" title="Remove this step">✕</button></td></tr>`;
  }).join("");
  $("im-detail").innerHTML = `<div class="im-head"><div><h3>${d.isNew ? "New item " : ""}${escapeHtml(d.code)}</h3>`
    + `<label class="im-sub">Description <input type="text" id="im-desc" value="${escapeHtml(d.description)}"></label></div>`
    + `<div class="im-actions"><button type="button" class="primary" id="im-save">Save</button>`
    + `<button type="button" class="ghost-btn" id="im-cancel">Cancel</button></div></div>`
    + `<table class="im-steps editing"><thead><tr><th>#</th><th>Type</th><th>Process</th><th>Cycle</th><th>Allotted</th><th>Suggested</th><th></th></tr></thead><tbody>${rows}</tbody></table>`
    + `<button type="button" class="ghost-btn" id="im-addstep"${d.steps.length >= 12 ? " disabled" : ""}>+ Add step at the end</button>`
    + `<p class="im-note">Cycle times are the original times. The plan adds ${Math.round((imData.planning_factor - 1) * 100)}% to CNC/VMC steps.</p>`
    + `<p class="im-error" id="im-error" role="alert"></p>`;
}

function imMutate(fn) { fn(imDraft); imDraft.dirty = true; renderItemEditor(); }

function imSetKind(i, kind) {
  imMutate((d) => {
    const s = d.steps[i];
    if (kind === "outsourced") { s.allotted = "OS"; s.suggested = ""; }
    if (kind === "dispatch") { s.allotted = ""; s.suggested = ""; s.cycle = null; if (!/DISPATCH/i.test(s.name)) s.name = "DISPATCH"; }
    if (kind === "machine" && s.allotted === "OS") s.allotted = "";
    s.kind = kind;
  });
}

async function imSave() {
  const d = imDraft;
  const body = { code: d.code, description: d.description,
                 steps: d.steps.map((s) => ({ name: s.name, cycle: s.cycle, allotted: s.allotted || "", suggested: s.suggested || "" })) };
  if (!d.isNew) body.version = d.version;
  const btn = $("im-save");
  if (btn) btn.disabled = true;        // one click, one write
  let res;
  try {
    res = await fetch("/item-master", { method: d.isNew ? "POST" : "PUT",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  } catch (e) {
    $("im-error").textContent = "Could not reach the server: " + e.message;
    if (btn) btn.disabled = false;
    return;
  }
  if (!res.ok) {
    if (btn) btn.disabled = false;
    let msg = await res.text();
    try { msg = JSON.parse(msg).detail || msg; } catch (e) { /* plain text */ }
    $("im-error").textContent = msg;
    return;
  }
  const saved = (await res.json()).item;
  imDraft = null; imSelected = saved.code; imData = null;
  setStatus(`Saved ${saved.code}. Updating the plan.`);
  await renderItemMaster();
  await runPlan(false);
  if (!$("status").classList.contains("status-error")) setStatus(`Saved ${saved.code}. The plan is updated.`);
}

async function imDelete(code) {
  if (!confirm(`Delete item ${code}? This cannot be undone.`)) return;
  const res = await fetch("/item-master/delete", { method: "POST",
    headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code }) });
  if (!res.ok) { let m = await res.text(); try { m = JSON.parse(m).detail; } catch (e) { /* */ } setStatus(m, true); return; }
  imSelected = null; imData = null;
  setStatus(`Deleted ${code}. Updating the plan.`);
  await renderItemMaster();
  await runPlan(false);
  if (!$("status").classList.contains("status-error")) setStatus(`Deleted ${code}. The plan is updated.`);
}

function imNewItem() {
  const code = (prompt("Item code for the new item?") || "").trim();
  if (!code) return;
  if (imData.items.some((x) => x.code === code)) { setStatus(`Item ${code} already exists.`, true); return; }
  const from = (prompt("Copy the steps of another item? Type its code, or leave blank to start empty.") || "").trim();
  const src = from ? imData.items.find((x) => x.code === from) : null;
  if (from && !src) { setStatus(`No item ${from} to copy from. Starting empty.`, true); }
  imSelected = code;
  imStartEdit({ code, description: src ? src.description : "", version: null,
                steps: src ? src.steps : [imBlankStep()] }, true);
}

function imLeaveOk() { return !imDraft || !imDraft.dirty || confirm("You have unsaved changes to this item. Throw them away?"); }

function wireItemMaster() {
  $("im-search").addEventListener("input", () => renderItemMaster());
  $("im-needs").addEventListener("change", () => renderItemMaster());
  $("im-new").addEventListener("click", () => { if (imLeaveOk()) { imDraft = null; imNewItem(); } });
  $("im-list").addEventListener("click", (e) => {
    const b = e.target.closest(".im-item"); if (!b) return;
    if (!imLeaveOk()) return;
    imDraft = null; imSelected = b.dataset.code;
    renderItemMaster().then(() => {   // on a phone the steps sit below the list: bring them into view
      if (window.innerWidth <= 760) $("im-detail").scrollIntoView({ behavior: "smooth", block: "start" });
    });
  });
  const box = $("im-detail");
  box.addEventListener("click", (e) => {
    const t = e.target; const i = +t.dataset.i;
    if (t.id === "im-edit") imStartEdit(imData.items.find((x) => x.code === imSelected), false);
    else if (t.id === "im-delete") imDelete(imSelected);
    else if (t.id === "im-cancel") { if (imLeaveOk()) { imDraft = null; imData = null; renderItemMaster(); } }   // re-read, so a change saved elsewhere shows
    else if (t.id === "im-save") imSave();
    else if (t.id === "im-addstep") imMutate((d) => d.steps.push(imBlankStep()));
    else if (t.classList.contains("im-up")) imMutate((d) => d.steps.splice(i - 1, 0, d.steps.splice(i, 1)[0]));
    else if (t.classList.contains("im-down")) imMutate((d) => d.steps.splice(i + 1, 0, d.steps.splice(i, 1)[0]));
    else if (t.classList.contains("im-ins")) imMutate((d) => { if (d.steps.length < 12) d.steps.splice(i + 1, 0, imBlankStep()); });
    else if (t.classList.contains("im-del")) imMutate((d) => d.steps.splice(i, 1));
    else if (t.classList.contains("im-mx")) imMutate((d) => {
      const s = d.steps[i]; s[t.dataset.f] = imTokens(s[t.dataset.f]).filter((x) => x !== t.dataset.id).join("/");
    });
  });
  box.addEventListener("change", (e) => {
    const t = e.target; const i = +t.dataset.i;
    if (t.classList.contains("im-kind")) imSetKind(i, t.value);
    else if (t.classList.contains("im-madd") && t.value) imMutate((d) => {
      const s = d.steps[i]; const ids = imTokens(s[t.dataset.f]); ids.push(t.value); s[t.dataset.f] = ids.join("/");
    });
  });
  box.addEventListener("input", (e) => {
    const t = e.target; if (!imDraft) return; const i = +t.dataset.i;
    if (t.id === "im-desc") imDraft.description = t.value;
    else if (t.classList.contains("im-name")) imDraft.steps[i].name = t.value;
    else if (t.classList.contains("im-cyc")) {
      const v = t.value === "" ? null : Number(t.value);
      imDraft.steps[i].cycle = v === null ? null : (imDraft.steps[i].kind === "outsourced" ? v * 60 : v);
    } else return;
    imDraft.dirty = true;     // typing never re-renders, so focus stays in the box
  });
  window.addEventListener("beforeunload", (e) => { if (imDraft && imDraft.dirty) { e.preventDefault(); e.returnValue = ""; } });
}
// ===== end Item Process Master =====

// Wire the admin controls (null-guarded — they're absent/hidden for the user role).
const _runBtn = $("run-btn");
if (_runBtn) _runBtn.onclick = () => runPlan(true);   // explicit admin Plan → persist
// Plan-start date: keep the DD-MM-YYYY echo in sync as the admin changes it.
// The "Start from today" checkbox disables the picker and echoes today (auto).
const _psField = $("cfg-plan-start");
if (_psField) { _psField.addEventListener("change", updatePlanStartEcho); }
const _autoField = $("cfg-start-auto");
if (_autoField) { _autoField.addEventListener("change", updatePlanStartEcho); }
updatePlanStartEcho();
// Settings & Optimize are now their own nav destinations (Settings view / Schedule
// view) — no disclosure toggles. Optimize Start/Stop wire directly.
const _optStart = $("optimize-start");
if (_optStart) _optStart.onclick = startOptimize;
const _optStop = $("optimize-stop");
if (_optStop) _optStop.onclick = stopOptimize;
// Operator absences: add is admin-only (button is CSS-hidden for the user role,
// but the handler is harmless to wire either way — the server enforces the role).
const _absAdd = $("absence-add");
if (_absAdd) _absAdd.onclick = addAbsence;
// Machine maintenance: add is admin-only (the row is CSS-hidden for the user role;
// the handler is harmless to wire either way — the server enforces the role).
const _downAdd = $("downtime-add");
if (_downAdd) _downAdd.onclick = addMachineDowntime;
// Operators & shifts: add is admin-only (row wrapped in admin-only, so it's
// CSS-hidden for the user role too; the handler is harmless to wire either
// way — the server enforces the role).
const _opAdd = $("op-add-btn");
if (_opAdd) _opAdd.onclick = addOperator;
// Production analysis: month input defaults to this month; Preview/Download work
// for both roles (owner request, 2026-10-21).
const _paMonthEl = $("pa-month");
if (_paMonthEl) _paMonthEl.value = paDefaultMonth();
const _paPreviewBtn = $("pa-preview-btn");
if (_paPreviewBtn) _paPreviewBtn.onclick = previewProductionAnalysis;
const _paDownloadBtn = $("pa-download-btn");
if (_paDownloadBtn) _paDownloadBtn.onclick = downloadProductionAnalysis;
// Add New Orders: admin-only (the button is inside an admin-only card, CSS-hidden
// for the user role; the handler is harmless to wire either way — every function
// it calls checks the role itself, and the server enforces it too).
const _noAddLine = $("no-add-line");
if (_noAddLine) _noAddLine.onclick = addNewOrderLine;
const _noQuoteBtn = $("no-quote-btn");
if (_noQuoteBtn) _noQuoteBtn.onclick = quoteNewOrders;

// Boot: learn the role, restore the last view, then auto-load the current plan (no
// persist) so the schedule/Gantt/views populate without a Plan click.
(async function boot() {
  // "Still loading" bump for a cold Render instance waking up — cleared by
  // bootLoadingSuccess()/bootLoadingError() the moment the first /run response
  // (in runPlan()) lands, success or failure.
  bootLoadingTimer = setTimeout(() => {
    const el = $("boot-loading");
    if (el) el.textContent = "Still loading. The server may be waking up after a quiet period, "
      + "of inactivity, this can take up to a minute…";
  }, 5000);
  await initSession();
  window.addEventListener("hashchange", onHashChange);
  document.querySelectorAll(".nav-item").forEach((n) => {
    n.addEventListener("click", (e) => { e.preventDefault(); showView(n.dataset.view, true); });
  });
  wireItemMaster();   // before the first showView, so the tab is live if it is the landing view
  // Land on the hash's view, else the last view visited (defaults to Orders).
  const initial = VIEWS.includes(location.hash.replace(/^#/, "")) ? location.hash.replace(/^#/, "") : lastView();
  showView(initial, true);
  // Operators & shifts / Absences are read-only for the user role but still
  // visible (only their edit controls are admin-only) — load for both roles.
  loadAbsences();
  loadMachineDowntime();
  loadOperators();
  wireShopMasters();
  loadMachines();
  loadHolidays();
  // Add New Orders is genuinely admin-only (GET /new-orders/drafts 403s for the
  // user role), so only load it once the role is known and admin — unlike the
  // three calls above, which are role-open and safe to fire for everyone.
  if (newOrdersAllowed()) loadNewOrders();
  await runPlan(false);
  // A search may still be running (or have finished) from before a page reload.
  // Resume the progress display so a refresh mid-run never loses the work — the
  // Optimize card lives on the Schedule view and updates in place. Both roles:
  // the panel is read-only for a user but they still need to see a search is
  // running (2026-08-09 role-parity fix), and GET /optimize/status is role-open.
  //
  // A preponed (Add New Orders) search shares this same slot but is a DIFFERENT
  // kind of job (`st.kind === "quote"`) — `renderOptimizeResult` deliberately
  // hides the Settings panel for it, so resuming with `pollOptimizeStatus()`
  // would poll forever with nothing ever shown. A 10-to-30-minute search that
  // outlives a reload (or a Render spin-down and wake) must resume on the
  // Add New Orders panel instead, or the finished result is stuck behind
  // pressing the button again — which just starts a brand new search.
  try {
    const st = await (await fetch("/optimize/status")).json();
    if (st.kind === "quote") {
      if (newOrdersAllowed() && (st.state === "running" || st.state === "done")) {
        // The panel's skeleton is normally built by showPreponePanel() when the
        // director presses "I need one earlier" — on a fresh page load nothing
        // has built it yet, so give pollPreponeStatus()/renderPreponeResult()
        // somewhere to write without needing that click first.
        const el = $("no-prepone");
        if (el && !$("no-prepone-progress")) {
          el.classList.remove("hidden");
          el.innerHTML = '<h3>Ask for an earlier date</h3>'
            + '<div id="no-prepone-progress" class="status"></div>'
            + '<div id="no-prepone-result"></div>';
        }
        pollPreponeStatus();
      }
    } else if (st.state === "running" || (st.state === "done" && st.best)) {
      pollOptimizeStatus();
    }
  } catch (e) { /* status is cosmetic at boot */ }
})();

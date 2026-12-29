"use strict";

// ---------------------------------------------------------------- helpers
const $ = (id) => document.getElementById(id);
// The same key as the machine dashboard (ui/index.html), so the machine picked
// in one dashboard is also the one shown in the other.
const DEVICE_STORAGE_KEY = "ufameasy_selected_device";
// The machine this page is showing: the ?device_id= in the URL, else the one
// picked last time. The server still checks it belongs to this account, so a
// stale value simply 404s and we fall back to the account's first machine.
const deviceParam = new URLSearchParams(location.search).get("device_id")
  || (() => { try { return localStorage.getItem(DEVICE_STORAGE_KEY); } catch { return null; } })();
// api("logs", "limit=50") -> api/customer/logs?limit=50&device_id=...
const api = (path, query = "") => {
  const parts = [query, deviceParam ? `device_id=${encodeURIComponent(deviceParam)}` : ""].filter(Boolean);
  return `api/customer/${path}${parts.length ? "?" + parts.join("&") : ""}`;
};

// ------------------------------------------------------------ header links
// Only the pages this account really has: the machine dashboard (if its
// organisation has it), the organisation console and own password (admins).
fetch("api/me", { credentials: "same-origin" })
  .then((res) => (res.ok ? res.json() : null))
  .then((me) => {
    if (!me) return;
    const perms = me.permissions || [];
    const admin = perms.includes("manage_users") || perms.includes("manage_company_machines");
    if ($("machineDashLink")) $("machineDashLink").hidden = !me.machine_dashboard;
    if ($("orgConsoleLink")) $("orgConsoleLink").hidden = !perms.includes("manage_company_machines") || perms.includes("manage_users");
    if ($("ownPasswordLink")) $("ownPasswordLink").hidden = !admin;
  })
  .catch(() => {});

// ------------------------------------------------------------ machine picker
async function initMachinePicker() {
  // One dropdown in the laptop header, one in the phone/tablet header; CSS shows one.
  const pickers = [["machineSelect", "machineName"], ["mobileMachineSelect", "mobileMachineName"]]
    .map(([select, name]) => [$(select), $(name)]).filter(([select]) => select);
  if (!pickers.length) return;
  let data;
  try {
    const res = await fetch(api("machines"), { credentials: "same-origin" });
    if (res.status === 404 && deviceParam) {
      // A machine this account cannot see (picked by another login on this
      // browser, or an old link): forget it and show the account's own.
      try { localStorage.removeItem(DEVICE_STORAGE_KEY); } catch { /* private mode */ }
      const params = new URLSearchParams(location.search);
      params.delete("device_id");
      const query = params.toString();
      location.replace(location.pathname + (query ? "?" + query : "") + location.hash);
      return;
    }
    if (!res.ok) return;
    data = await res.json();
  } catch { return; }
  const machines = (data && data.machines) || [];
  const selected = (data && data.selected) || deviceParam;
  if (selected) {
    try { localStorage.setItem(DEVICE_STORAGE_KEY, selected); } catch { /* private mode */ }
  }
  const current = machines.find((m) => m.device_id === selected);
  if (current) for (const [, name] of pickers) name.textContent = current.name;
  // One machine needs no picker: the name alone is clearer.
  if (machines.length < 2) return;
  for (const [select, name] of pickers) {
    clear(select);
    for (const m of machines) {
      const label = m.status === "provisioned" ? `${m.name} (waiting)` : m.name;
      select.append(el("option", { value: m.device_id, text: label }));
    }
    select.value = selected || machines[0].device_id;
    select.hidden = false;
    name.hidden = true;
    select.addEventListener("change", () => {
      const next = select.value;
      try { localStorage.setItem(DEVICE_STORAGE_KEY, next); } catch { /* private mode */ }
      // Reload with the machine in the URL so every panel refetches for it.
      const params = new URLSearchParams(location.search);
      params.set("device_id", next);
      location.search = params.toString();
    });
  }
}
const TZ = "Asia/Kolkata";
const MAX_RUN_ROWS = 15;          // on-screen job history collapses after 15 runs until "Show all runs" is clicked
const TIMELINE_ROW_DAYS = 7;      // longer periods are drawn as one bar per day
// This matches the server's safe default.  The first report response supplies
// the install-specific CUSTOMER_REPORT_MAX_DAYS value when it is customised.
const DEFAULT_MAX_PERIOD_DAYS = 366;
const DEBOUNCE_MS = 300;
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

const fmtTime = new Intl.DateTimeFormat("en-GB", { timeZone: TZ, hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
const fmtIsoDate = new Intl.DateTimeFormat("en-CA", { timeZone: TZ, year: "numeric", month: "2-digit", day: "2-digit" });
const fmtNumber = new Intl.NumberFormat("en-GB");

function el(tag, props = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else node.setAttribute(key, value);
  }
  for (const child of [].concat(children)) {
    if (child !== null && child !== undefined) node.append(child);
  }
  return node;
}
function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }
function setText(id, value) { $(id).textContent = value; }
function calendarDate(iso) { const [y, m, d] = iso.split("-").map(Number); return new Date(Date.UTC(y, m - 1, d, 12)); }
function isoAddDays(iso, days) { const d = calendarDate(iso); d.setUTCDate(d.getUTCDate() + days); return d.toISOString().slice(0, 10); }
function daysBetween(fromIso, toIso) { return Math.round((calendarDate(toIso) - calendarDate(fromIso)) / 86400000); }
function todayIso() { return fmtIsoDate.format(new Date()); }

// Dates read the same everywhere (page, print, PDF): "17 Nov 2026"; times "14:19".
function fmtDay(iso) { const [y, m, d] = iso.split("-").map(Number); return `${d} ${MONTHS[m - 1]} ${y}`; }
function fmtWeekdayDay(iso) { return `${WEEKDAYS[calendarDate(iso).getUTCDay()]}, ${fmtDay(iso)}`; }
function fmtDate(date) { return fmtDay(fmtIsoDate.format(date)); }
function fmtDateTime(date) { return `${fmtDate(date)}, ${fmtTime.format(date)}`; }
function fmtPeriod(period) { return period.from === period.to ? fmtDay(period.from) : `${fmtDay(period.from)} to ${fmtDay(period.to)}`; }
function plural(count, word) { return `${fmtNumber.format(count)} ${word}${count === 1 ? "" : "s"}`; }

function duration(seconds) {
  if (seconds === null || seconds === undefined || !Number.isFinite(Number(seconds))) return "—";
  const total = Math.max(0, Math.round(Number(seconds)));
  if (total === 0) return "0 min";
  if (total < 60) return "< 1 min";
  const minutes = Math.round(total / 60), h = Math.floor(minutes / 60), m = minutes % 60;
  if (!h) return `${m} min`;
  return m ? `${h} h ${m} min` : `${h} h`;
}
function toast(message) {
  const box = $("toast");
  box.textContent = message;
  box.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { box.hidden = true; }, 4000);
}
function request(url, options = {}) { return fetch(url, { credentials: "same-origin", ...options }); }
function needsLogin(response) { if (response.status === 401) { location.assign("login"); return true; } return false; }
function setPressed(groupId, attr, value) {
  $(groupId).querySelectorAll("button").forEach((button) => {
    const on = button.dataset[attr] === value;
    button.classList.toggle("is-active", on);
    button.setAttribute("aria-pressed", String(on));
  });
}

// ---------------------------------------------------------------- report state
// The report follows the period: choosing a period or changing a date reloads it
// after a short pause. Download PDF, Print and Download CSV always use that period.
const R = { period: "week", from: "", to: "", data: null, allRuns: false, timer: null, debounce: null, loading: false, missed: 0, seq: 0, abort: null, printWhenReady: false, valid: true, maxPeriodDays: DEFAULT_MAX_PERIOD_DAYS };

function presetRange(period) {
  const today = todayIso();
  if (period === "today") return [today, today];
  if (period === "month") return [`${today.slice(0, 8)}01`, today];
  const weekday = (calendarDate(today).getUTCDay() + 6) % 7;   // Monday = 0
  return [isoAddDays(today, -weekday), today];
}

function reportQuery() { return new URLSearchParams({ from: R.from, to: R.to }).toString(); }

function reportError(message = "") {
  const box = $("reportError");
  box.hidden = !message;
  box.textContent = message;
}
function dateError(message = "") {
  const box = $("dateError");
  box.hidden = !message;
  box.textContent = message;
  for (const id of ["fromDate", "toDate"]) {
    if (message) $(id).setAttribute("aria-invalid", "true"); else $(id).removeAttribute("aria-invalid");
  }
}

function setActionsEnabled(enabled) {
  R.valid = enabled;
  for (const id of ["downloadPdf", "downloadCsv"]) {
    const link = $(id);
    link.classList.toggle("is-disabled", !enabled);
    if (enabled) link.removeAttribute("aria-disabled"); else link.setAttribute("aria-disabled", "true");
  }
}

function updateDownloadLinks() {
  const query = reportQuery();
  $("downloadPdf").href = api("report/usage.pdf", query);
  $("downloadCsv").href = api("report/jobs.csv", query);
}

function setLoading(on) {
  $("reportBody").classList.toggle("is-loading", on);
  $("reportBody").setAttribute("aria-busy", String(on));
  setText("reportLoading", on ? "Updating report…" : "");
}

function choosePeriod(period) {
  R.period = period;
  setPressed("periodButtons", "period", period);
  const custom = period === "custom";
  $("customDates").hidden = !custom;
  $("fromDate").disabled = $("toDate").disabled = !custom;
  if (custom) {
    $("fromDate").value = R.from;
    $("toDate").value = R.to;
    $("fromDate").focus();
    return;                                // same dates as now: nothing to reload until one changes
  }
  dateError();
  setActionsEnabled(true);
  queueReport(...presetRange(period));
}

function customRange() {
  const from = $("fromDate").value, to = $("toDate").value;
  let message = "";
  if (!from || !to) message = "Choose both a From and a To date.";
  else if (to < from) message = "The To date must be on or after the From date.";
  else if (to > todayIso()) message = "The To date cannot be in the future.";
  else if (daysBetween(from, to) + 1 > R.maxPeriodDays) message = `Choose a period of ${R.maxPeriodDays} days or less.`;
  dateError(message);
  setActionsEnabled(!message);
  return message ? null : [from, to];
}

function onDateChange() {
  const range = customRange();
  if (range) { queueReport(...range); return; }
  clearTimeout(R.debounce);               // an invalid range never replaces the report on screen
  R.debounce = null;
  R.printWhenReady = false;
  if (!R.loading) setLoading(false);
}

function queueReport(from, to) {
  if (from === R.from && to === R.to && R.data && !R.loading && !R.debounce) return;
  R.from = from;
  R.to = to;
  R.allRuns = false;
  updateDownloadLinks();
  setLoading(true);
  clearTimeout(R.debounce);
  R.debounce = setTimeout(() => { R.debounce = null; loadReport(); }, DEBOUNCE_MS);
}

async function loadReport({ quiet = false } = {}) {
  if (currentPage() !== "report") return;
  if (quiet && (R.loading || R.debounce)) return;   // a background refresh never replaces a user's request
  if (R.abort) R.abort.abort();                    // the newest period always wins
  const seq = ++R.seq, controller = new AbortController();
  R.abort = controller;
  R.loading = true;
  if (!quiet) { reportError(); setLoading(true); }
  updateDownloadLinks();
  try {
    const response = await request(api("report", reportQuery()), { signal: controller.signal });
    if (seq !== R.seq || needsLogin(response)) return;
    if (response.status === 400) {
      reportError(`This period cannot be shown. Choose up to ${R.maxPeriodDays} days, ending today or earlier.`);
      R.printWhenReady = false;
      return;
    }
    if (!response.ok) throw new Error(String(response.status));
    const data = await response.json();
    if (seq !== R.seq) return;
    if (Number.isInteger(data.max_period_days) && data.max_period_days > 0) {
      R.maxPeriodDays = data.max_period_days;
    }
    R.data = data;
    R.missed = 0;
    $("offlineNotice").hidden = true;
    renderReport(R.data);
    if (R.printWhenReady) { R.printWhenReady = false; setTimeout(() => window.print(), 0); }
  } catch {
    if (seq !== R.seq) return;             // replaced by a newer request
    R.missed += 1;
    R.printWhenReady = false;
    if (R.data) {
      const savedAt = fmtTime.format(new Date(R.data.generated_at));
      setText("offlineNotice", `Connection lost. Showing last saved data from ${savedAt} IST.`);
      $("offlineNotice").hidden = R.missed < 2;
    }
    else reportError("Could not load the report. Try again.");
  } finally {
    if (seq === R.seq) {
      R.loading = false;
      R.abort = null;
      if (!R.debounce) setLoading(false);
      scheduleRefresh();
    }
  }
}

function scheduleRefresh() {
  clearTimeout(R.timer);
  // Only a period that includes today changes while you watch it, and skip background tabs.
  if (document.hidden) return;
  if (R.to >= todayIso()) R.timer = setTimeout(() => loadReport({ quiet: true }), R.missed ? 60000 : 30000);
}

// ---------------------------------------------------------------- report rendering
// Wording and numbers match the PDF (server/customer_report_pdf.py).
// When the machine last sent data, not when this page was refreshed.
function showLastData(iso) {
  const at = iso ? new Date(iso) : null;
  if (!at || !Number.isFinite(at.getTime())) { setText("freshness", "Last updated —"); return; }
  const today = fmtIsoDate.format(at) === todayIso();
  setText("freshness", `Last updated ${today ? fmtTime.format(at) : fmtDateTime(at)} IST`);
}
// The server writes the text, so the page, the PDF and the CSV files say the same.
function showDataNote(id, note) {
  if ($(id).textContent !== (note || "")) setText(id, note || "");
  $(id).hidden = !note;
}

function renderReport(d) {
  const generated = new Date(d.generated_at);
  const machineName = d.machine_label || d.machine_name || "Machine 01";
  setText("machineName", machineName);
  setText("mobileMachineName", machineName);
  showLastData(d.last_data_at);
  showDataNote("reportDataNote", d.data_note);
  setText("printMachine", machineName);
  setText("printPeriod", fmtPeriod(d.period));
  setText("printGenerated", `${fmtDateTime(generated)} IST`);
  renderRunning(d);
  renderKpis(d);
  renderParts(d);
  renderTimeline(d);
  renderFrequency(d);
  renderJobs(d);
}

function operatorName(name) { return typeof name === "string" && name && name !== "—" ? name : null; }

// Show/hide the "Running now" slot under the toolbar; height animates (see .running-slot in app.css).
let runningAnimTimer = null;
function setRunningVisible(show) {
  const slot = $("runningSlot");
  if (!slot || slot.classList.contains("is-open") === show) return;
  clearTimeout(runningAnimTimer);
  slot.classList.add("is-animating");
  if (show) {
    slot.hidden = false;
    void slot.offsetHeight; // commit the collapsed state so the open transition runs
    slot.classList.add("is-open");
  } else {
    slot.classList.remove("is-open");
  }
  runningAnimTimer = setTimeout(() => {
    slot.classList.remove("is-animating");
    if (!slot.classList.contains("is-open")) slot.hidden = true;
  }, 300);
}

function setRunningState(paused) {
  $("runningNow").classList.toggle("is-paused", paused);
  const pill = $("runningState");
  pill.className = `pill ${paused ? "pill-paused" : "pill-running"}`;
  pill.textContent = paused ? "Paused now" : "Running now";
}

function setRow(id, text) { const node = $(id); node.textContent = text; node.hidden = !text; }

function renderRunning(d) {
  const run = d.running_now;
  setRunningVisible(Boolean(run));
  if (!run) return;
  setRunningState(run.state === "paused");
  setText("runningFile", run.file_name ? run.display_name : "File not recorded");
  const started = new Date(run.started_at);
  setRow("runningSince", Number.isFinite(started.getTime()) ? `Started ${fmtTime.format(started)} · ${duration(run.seconds_so_far)} so far` : "");
  let line = "";
  if (run.approx_line && run.total_lines) line = `Line ≈ ${fmtNumber.format(run.approx_line)} of ${fmtNumber.format(run.total_lines)}`;
  else if (run.total_lines) line = `${fmtNumber.format(run.total_lines)} lines`;
  setRow("runningLine", line);
  const name = operatorName(run.operator);
  setRow("runningOperator", name ? `Operator: ${name}` : "");
}

// Jobs started = completed + stopped early + machine faults + not finished.
// jobs_summary.stopped_early counts every early end, faults included.
function jobCounts(d) {
  const s = d.jobs_summary;
  const source = d.runs || d.jobs || [];
  const running = source.filter((job) => job.result === "running").length;
  const paused = source.filter((job) => job.result === "paused").length;
  return {
    started: s.count + s.not_closed,
    completed: s.completed,
    stopped: Math.max(0, s.stopped_early - s.faults),
    faults: s.faults,
    running,
    paused,
    noEnd: Math.max(0, s.not_closed - running - paused),
  };
}

function renderKpis(d) {
  const t = d.totals, c = jobCounts(d);
  setText("kpiRun", duration(t.running_seconds));
  setText("kpiRunSub", `Paused ${duration(t.paused_seconds)} · Idle ${duration(t.idle_seconds)}`);
  setText("kpiJobs", fmtNumber.format(c.started));
  const notFinished = [];
  if (c.running) notFinished.push(`${c.running} still running`);
  if (c.paused) notFinished.push(`${c.paused} still paused`);
  if (c.noEnd) notFinished.push(`${c.noEnd} with no end recorded`);
  setText("kpiJobsSub", notFinished.length ? `incl. ${notFinished.join(" and ")}` : "");
  setText("kpiDone", fmtNumber.format(c.completed));
  setText("kpiDoneSub", c.started ? `${Math.round((100 * c.completed) / c.started)}% of jobs started` : "");
  setText("kpiStopped", fmtNumber.format(c.stopped));
  setText("kpiFaults", fmtNumber.format(c.faults));
}

// ---------------------------------------------------------------- parts by mould
// Shown exactly as UFAMeasy counts them (server: production_report in customer_report.py).
// One row per mould with its count; clicking it lists every run (newest
// first): when, who, its status, what it hardened and its run time.
const ENTRY_STATE = { complete: "Completed", partial: "Partial", in_progress: "In progress" };
const openMoulds = new Set();   // kept open across the automatic refresh

function hardenedText(entry) {
  const parts = [];
  if (entry.faces) parts.push(plural(entry.faces, "face"));
  if (entry.edges) parts.push(plural(entry.edges, "edge"));
  if (entry.cavity) parts.push(entry.cavity === 1 ? "Cavity" : `${entry.cavity} cavities`);
  return parts.join(" · ") || "—";
}

function renderParts(d) {
  const box = $("partsList"), p = d.production || { parts: 0, moulds: [] };
  const showOperator = d.operator_visible !== false;
  clear(box);
  for (const mould of p.moulds) {
    const key = mould.mould.toLowerCase();
    const open = openMoulds.has(key);
    const head = ["Time", ...(showOperator ? ["Operator"] : []), "Status", "Hardened", "Run time"];
    const rows = (mould.entries || []).map((entry) => el("tr", {}, [
      el("td", { class: "nowrap", "data-label": "Time", text: entry.counted_at ? fmtDateTime(new Date(entry.counted_at)) : "—" }),
      ...(showOperator ? [el("td", { "data-label": "Operator", text: entry.operator && entry.operator !== "—" ? entry.operator : "—" })] : []),
      el("td", { "data-label": "Status" }, [el("span", { class: `entry-state state-${entry.state}`, text: ENTRY_STATE[entry.state] || entry.state })]),
      el("td", { "data-label": "Hardened", text: hardenedText(entry) }),
      el("td", { class: "nowrap", "data-label": "Run time", text: duration(entry.run_seconds) }),
    ]));
    const runs = el("div", { class: "mould-runs" }, [
      el("table", { class: "runs-table" }, [
        el("thead", {}, [el("tr", {}, head.map((h) => el("th", { text: h })))]),
        el("tbody", {}, rows),
      ]),
    ]);
    runs.hidden = !open;
    const button = el("button", { type: "button", class: "mould-row", "aria-expanded": String(open) }, [
      el("span", { class: "mould-chevron", "aria-hidden": "true", text: "›" }),
      el("span", { class: "part-row-name", text: mould.mould }),
      el("strong", { class: "mould-count", text: plural(mould.parts, "part") }),
    ]);
    button.addEventListener("click", () => {
      const now = runs.hidden;
      runs.hidden = !now;
      button.setAttribute("aria-expanded", String(now));
      if (now) openMoulds.add(key); else openMoulds.delete(key);
    });
    box.append(el("div", { class: "part-mould" }, [button, runs]));
  }
  $("partsEmpty").hidden = p.moulds.length > 0;
  setText("partsHint", p.parts ? `${plural(p.parts, "part")} in this period` : "");
}

const STATE_LABELS = { running: "Running", paused: "Paused", idle: "Idle", off: "Off" };

function dayNote(day) {
  if (day.is_future) return "";
  const run = day.running_seconds, paused = day.paused_seconds, idle = day.idle_seconds;
  if (!run && !paused && !idle) return "No activity";
  const parts = [`Run ${duration(run)}`];
  if (paused) parts.push(`paused ${duration(paused)}`);
  parts.push(`idle ${duration(idle)}`);
  return parts.join(", ");
}

function faultLabel(count) { return count ? `, ${plural(count, "machine fault")}` : ""; }

function renderTimeline(d) {
  const box = $("timeline");
  clear(box);
  setText("timelineHint", `Shift hours ${d.shift.start}–${d.shift.end}`);
  const hasActivity = d.days.some((day) => day.running_seconds || day.paused_seconds || day.idle_seconds || day.faults.length);
  if (!hasActivity) {
    box.className = "timeline";
    box.append(el("p", { class: "empty-state", text: "No activity in this period.", title: "No activity = no data in shift hours." }));
    return;
  }
  if (d.days.length <= TIMELINE_ROW_DAYS) renderTimelineRows(box, d);
  else renderTimelineBars(box, d);
}

function renderTimelineRows(box, d) {
  box.className = "timeline timeline-rows";
  for (const day of d.days) {
    const note = dayNote(day);
    const track = el("div", { class: `track${day.is_future ? " is-future" : ""}`, role: "img" });
    for (const seg of day.segments) {
      if (seg.state === "off") continue;   // the empty track means "off"
      const node = el("div", { class: `seg st-${seg.state}`, title: `${STATE_LABELS[seg.state]} ${fmtTime.format(new Date(seg.from))}–${fmtTime.format(new Date(seg.to))}` });
      node.style.left = `${seg.left * 100}%`;
      node.style.width = `${seg.width * 100}%`;
      track.append(node);
    }
    for (const at of day.faults) {
      const mark = el("div", { class: "fault", title: "Machine fault: emergency stop or lost connection" });
      mark.style.left = `${at * 100}%`;
      track.append(mark);
    }
    track.setAttribute("aria-label", `${fmtWeekdayDay(day.date)}: ${note || "not reached yet"}${faultLabel(day.faults.length)}`);
    box.append(el("div", { class: "timeline-row" }, [
      el("span", { class: "day-label", text: fmtWeekdayDay(day.date) }),
      track,
      el("span", { class: "day-note", text: note }),
    ]));
  }
  const axis = el("div", { class: "axis" });
  const toMin = (v) => { const [h, m] = v.split(":").map(Number); return h * 60 + m; };
  const start = toMin(d.shift.start), end = toMin(d.shift.end), span = end - start;
  const step = span > 12 * 60 ? 120 : 60;
  for (let t = Math.ceil(start / 60) * 60; t <= end; t += step) {
    const pos = (t - start) / span;
    const hr = Math.floor(t / 60) % 24;
    const isMajor = (t % 180 === 0) || pos <= 0.001 || pos >= 0.999;
    const hh = String(hr).padStart(2, "0");
    const label = el("span", {
      text: `${hh}:${String(t % 60).padStart(2, "0")}`,
      class: isMajor ? "" : "minor",
      "data-short": hh,
    });
    if (pos <= 0.001) label.classList.add("first");
    else if (pos >= 0.999) label.classList.add("last");
    label.style.left = `${pos * 100}%`;
    axis.append(label);
  }
  box.append(el("div", { class: "timeline-row timeline-axis", "aria-hidden": "true" }, [el("span"), axis, el("span")]));
}

function dayFractions(day) {
  const f = { running: 0, paused: 0, idle: 0 };
  for (const seg of day.segments) if (seg.state in f) f[seg.state] += seg.width;
  return f;
}

function barLabels(days) {
  if (days.length <= 31) {
    return days.map((day, i) => {
      const [y, m, dd] = day.date.split("-").map(Number);
      return [String(dd), i === 0 || dd === 1 ? `${MONTHS[m - 1]} ${y}` : ""];
    });
  }
  return days.map((day, i) => {
    const [, m, dd] = day.date.split("-").map(Number);
    return [i % 7 === 0 && i < days.length - 3 ? `${dd} ${MONTHS[m - 1]}` : "", ""];   // no label clipped at the right edge
  });
}

function renderTimelineBars(box, d) {
  box.className = "timeline timeline-bars";
  const [sh, sm] = d.shift.start.split(":").map(Number), [eh, em] = d.shift.end.split(":").map(Number);
  const shiftSeconds = ((eh * 60 + em) - (sh * 60 + sm)) * 60;
  const columns = `repeat(${d.days.length}, minmax(0, 1fr))`;
  const plot = el("div", { class: "bars-plot" });
  const labels = el("div", { class: `bars-labels${d.days.length <= 31 ? " is-daily" : ""}`, "aria-hidden": "true" });
  const months = el("div", { class: "bars-months", "aria-hidden": "true" });
  plot.style.gridTemplateColumns = labels.style.gridTemplateColumns = months.style.gridTemplateColumns = columns;
  const names = barLabels(d.days);
  d.days.forEach((day, i) => {
    const note = dayNote(day), name = fmtWeekdayDay(day.date);
    const col = el("div", {
      class: `bar-col${day.is_future ? " is-future" : ""}`, role: "img",
      "aria-label": `${name}: ${note || "not reached yet"}${faultLabel(day.faults.length)}`,
      title: `${name}${note ? `\n${note}` : ""}${faultLabel(day.faults.length)}`,
    });
    const bar = el("div", { class: "bar" });
    if (!day.is_future) {
      const f = dayFractions(day);
      for (const state of ["running", "paused", "idle"]) {
        if (f[state] <= 0) continue;
        const part = el("div", { class: `bar-part st-${state}` });
        part.style.height = `${Math.min(1, f[state]) * 100}%`;
        bar.append(part);
      }
    }
    col.append(day.faults.length ? el("span", { class: "bar-fault" }) : el("span", { class: "bar-fault-space" }), bar);
    plot.append(col);
    labels.append(el("span", { text: names[i][0] }));
    months.append(el("span", { text: names[i][1] }));
  });
  const yAxis = el("div", { class: "bars-y", "aria-hidden": "true" }, [el("span", { text: duration(shiftSeconds) }), el("span", { text: "0 h" })]);
  const parts = [yAxis, plot, el("span"), labels];
  if (names.some((n) => n[1])) parts.push(el("span"), months);
  box.append(el("div", { class: "bars" }, parts));
}

const RESULT_VIEW = {
  completed: ["Completed", "result-completed"],
  stopped: ["Stopped early", "result-stopped"],
  aborted: ["Stopped early", "result-stopped"],
  failed: ["Machine fault", "result-failed"],
  running: ["Running", "result-running"],
  paused: ["Paused", "result-paused"],
  unrecorded: ["No end recorded", "result-unrecorded"],
  open: ["No end recorded", "result-unrecorded"],
};

// Why a job ended: "" when nothing applies (completed, running or paused), null when not recorded.
function reasonText(job) {
  if (job.result === "stopped" || job.result === "aborted") return "Stopped by operator";
  if (job.result === "failed") {
    const reported = job.reason || "";
    return reported && !reported.includes("[redacted]") && !reported.startsWith("Fault (reason not reported") ? reported : "Machine fault";
  }
  if (job.result === "unrecorded" || job.result === "open") return null;
  return "";
}

function jobCell(label, props = {}, children = []) { return el("td", { "data-label": label, ...props }, children); }
function mutedCell(text, extra = "", label = "") { return jobCell(label, { class: `not-recorded ${extra}`.trim(), text }); }

function fileCell(job) {
  if (!job.file_name) return mutedCell("Not recorded", "file-cell", "File");
  const td = jobCell("File", { class: "file-cell" });
  if (job.available) {
    const button = el("button", { class: "file-button", type: "button", text: job.display_name, title: "Preview this G-code file" });
    button.addEventListener("click", () => viewFile(job.file_name, button));
    td.append(button);
  } else {
    td.append(el("span", { text: job.display_name, title: job.display_name }));
  }
  return td;
}

function renderFrequency(d) {
  const body = $("freqBody"), foot = $("freqFoot");
  const files = [...(d.files || [])].sort((a, b) => (b.runs - a.runs) || (b.total_seconds - a.total_seconds) || a.display_name.localeCompare(b.display_name));
  clear(body);
  clear(foot);
  files.forEach((file) => {
    body.append(el("tr", {}, [
      fileCell(file),
      jobCell("Runs", { class: "nowrap", text: fmtNumber.format(file.runs) }),
      jobCell("Completed", { class: "nowrap", text: fmtNumber.format(file.done) }),
      jobCell("Stopped", { class: "nowrap", text: fmtNumber.format(file.stopped) }),
      jobCell("Total run time", { class: "nowrap", "data-short-label": "Time", text: duration(file.total_seconds) }),
    ]));
  });
  if (files.length) {
    const totalRuns = files.reduce((sum, f) => sum + (Number(f.runs) || 0), 0);
    const totalDone = files.reduce((sum, f) => sum + (Number(f.done) || 0), 0);
    const totalStopped = files.reduce((sum, f) => sum + (Number(f.stopped) || 0), 0);
    const totalSeconds = files.reduce((sum, f) => sum + (Number(f.total_seconds) || 0), 0);
    foot.append(el("tr", { class: "total-row" }, [
      el("td", { text: `Total: ${plural(files.length, "file")}` }),
      el("td", { class: "nowrap", "data-label": "Runs", text: fmtNumber.format(totalRuns) }),
      el("td", { class: "nowrap", "data-label": "Completed", text: fmtNumber.format(totalDone) }),
      el("td", { class: "nowrap", "data-label": "Stopped", text: fmtNumber.format(totalStopped) }),
      el("td", { class: "nowrap", "data-label": "Time", text: duration(totalSeconds) }),
    ]));
  }
  $("freqEmpty").hidden = files.length > 0;
  setText("freqHint", files.length ? "Sorted by runs" : "");
}

function renderJobs(d) {
  const body = $("jobsBody"), foot = $("jobsFoot"), table = $("jobsTable");
  const runs = d.runs || [];
  clear(body);
  clear(foot);
  runs.forEach((run, index) => {
    const [label, cls] = RESULT_VIEW[run.result] || [run.result, "result-unrecorded"];
    const start = new Date(run.started_at), operator = operatorName(run.operator), reason = reasonText(run);
    body.append(el("tr", { class: index >= MAX_RUN_ROWS ? "over-cap" : null }, [
      jobCell("Date", { class: "nowrap", text: fmtDate(start) }),
      jobCell("Start", { class: "nowrap", text: fmtTime.format(start) }),
      run.ended_at ? jobCell("End", { class: "nowrap", text: fmtTime.format(new Date(run.ended_at)) }) : mutedCell("—", "nowrap", "End"),
      fileCell(run),
      operator ? jobCell("Operator", { class: "cell-clip", text: operator, title: operator }) : mutedCell("—", "is-empty", "Operator"),
      jobCell("Run time", { class: "nowrap", text: duration(run.run_seconds) }),
      jobCell("Result", {}, el("span", { class: `result ${cls}`, text: label })),
      reason ? jobCell("Reason", { class: "cell-clip", text: reason, title: reason }) : mutedCell(reason === null ? "Not recorded" : "—", reason === null ? "" : "is-empty", "Reason"),
    ]));
  });
  table.classList.toggle("is-collapsed", !R.allRuns && runs.length > MAX_RUN_ROWS);
  if (runs.length) {
    const total = Number.isFinite(Number(d.job_total_run_seconds))
      ? Number(d.job_total_run_seconds)
      : runs.reduce((sum, run) => sum + (Number(run.run_seconds) || 0), 0);
    foot.append(el("tr", { class: "total-row" }, [
      el("td", { colspan: "5", text: `Total: ${plural(runs.length, "run")}` }),
      el("td", { class: "nowrap", colspan: "3", text: duration(total) }),
    ]));
  }
  $("jobsEmpty").hidden = runs.length > 0;
  const more = $("moreJobs");
  more.hidden = runs.length <= MAX_RUN_ROWS;
  more.textContent = R.allRuns ? "Show fewer runs" : "Show all runs";
  const mobileToggle = $("mobileJobsToggle");
  if (mobileToggle) {
    mobileToggle.hidden = runs.length <= MAX_RUN_ROWS;
    mobileToggle.textContent = R.allRuns ? "Newest" : "All runs";
  }
  setText("jobsHint", runs.length ? "Each run shown, newest first" : "");
}

// ---------------------------------------------------------------- print
// Print uses the A4 portrait print stylesheet in app.css; Download PDF downloads
// the same page made by the server (server/customer_report_pdf.py).
let printTitle = null;
addEventListener("beforeprint", () => {
  if (currentPage() !== "report" || !R.data) return;
  printTitle = document.title;
  document.title = `Usage report ${fmtPeriod(R.data.period)}`;
});
addEventListener("afterprint", () => {
  if (printTitle !== null) { document.title = printTitle; printTitle = null; }
});

// ---------------------------------------------------------------- file preview
async function viewFile(name, trigger) {
  const modal = $("fileModal");
  setText("fileModalTitle", name);
  setText("filePreview", "Loading preview…");
  setText("filePreviewMeta", "");
  $("downloadPreviewFile").href = api("files/download", `name=${encodeURIComponent(name)}`);
  $("downloadPreviewFile").setAttribute("download", name);
  $("closeFileModal").onclick = () => { modal.close(); trigger.focus(); };
  modal.showModal();
  try {
    const response = await request(api("files/view", `name=${encodeURIComponent(name)}&lines=500`));
    if (needsLogin(response)) return;
    if (!response.ok) throw new Error();
    const data = await response.json();
    setText("filePreview", data.lines.join("\n"));
    setText("filePreviewMeta", `${fmtNumber.format(data.total_lines)} lines${data.total_lines > data.lines.length ? ` · first ${data.lines.length} shown` : ""}`);
  } catch {
    setText("filePreview", "Preview is not available.");
  }
}

// ---------------------------------------------------------------- logs page
const L = { range: "week", severity: "", cursor: null, seq: 0, abort: null };
const fmtLogTime = { format: fmtDateTime };   // "17 Nov 2026, 14:19"

function istValue(value, endOfDay = false) {
  if (!value) return "";
  return `${value}T${endOfDay ? "23:59:59" : "00:00:00"}+05:30`;
}
function logBounds() {
  if (L.range === "custom") return { from: istValue($("logsFrom").value), to: istValue($("logsTo").value, true) };
  const [from, to] = presetRange(L.range);
  return { from: istValue(from), to: istValue(to, true) };
}
function logParams(cursor = "") {
  const b = logBounds(), p = new URLSearchParams({ limit: "50", from: b.from, to: b.to });
  if (L.severity) p.set("severity", L.severity);
  if (cursor) p.set("cursor", cursor);
  return p;
}
function logsError(message = "") { $("logsError").hidden = !message; $("logsError").textContent = message; }
function updateLogsDownload() { $("downloadLogs").href = api("logs/download", logParams()); }
function customLogsValid() { const f = $("logsFrom").value, t = $("logsTo").value; return f && t && new Date(f) <= new Date(t); }

async function loadLogs(append = false) {
  if (currentPage() !== "logs") return;
  if (L.abort) L.abort.abort();
  const seq = ++L.seq, controller = new AbortController();
  L.abort = controller;
  const timeoutId = setTimeout(() => controller.abort(), 15000);
  logsError();
  updateLogsDownload();
  try {
    const response = await request(api("logs", logParams(append ? L.cursor : "")), { signal: controller.signal });
    if (seq !== L.seq || needsLogin(response)) return;
    if (!response.ok) throw new Error();
    const rows = await response.json();
    if (seq !== L.seq) return;
    L.cursor = response.headers.get("X-Next-Cursor");
    showDataNote("logsDataNote", response.headers.get("X-Data-Note"));
    showLastData(response.headers.get("X-Last-Data"));
    const body = $("logsBody");
    if (!append) clear(body);
    for (const row of rows) {
      body.append(el("tr", {}, [
        el("td", { class: "nowrap", "data-label": "Time", text: row.time ? fmtLogTime.format(new Date(row.time)) : "—" }),
        el("td", { "data-label": "Severity", text: row.severity }),
        el("td", { "data-label": "Message", text: row.message || "" }),
      ]));
    }
    $("logsEmpty").hidden = body.children.length > 0;
    setText("logsState", `${body.children.length} events`);
    $("loadMore").hidden = !L.cursor;
  } catch {
    if (seq !== L.seq) return;
    logsError("Could not load logs. Try again.");
  } finally {
    clearTimeout(timeoutId);
    if (seq === L.seq) L.abort = null;
  }
}

// ---------------------------------------------------------------- routing and live updates
function currentPage() { return location.hash.slice(1) === "logs" ? "logs" : "report"; }
function route() {
  const page = currentPage();
  document.querySelectorAll("[data-page]").forEach((node) => { node.hidden = node.dataset.page !== page; });
  document.querySelectorAll("[data-route-link]").forEach((link) => {
    const on = link.dataset.routeLink === page;
    link.classList.toggle("is-active", on);
    if (on) link.setAttribute("aria-current", "page"); else link.removeAttribute("aria-current");
  });
  document.title = page === "logs" ? "Logs" : "Usage report";
  setText("mobilePageTitle", document.title);
  if (page === "logs") { clearTimeout(R.timer); loadLogs(); } else loadReport();
}

let lastLive = 0, liveTimer = null;
function applyLiveStatus(statusState, loadedFile) {
  const st = typeof statusState === "string" ? statusState.trim().toLowerCase() : "";
  const active = st === "running" || st === "printing" || st === "paused";
  if ($("runningSlot")) {
    setRunningVisible(active);
    if (active) {
      const paused = st === "paused";
      setRunningState(paused);
      if (typeof loadedFile === "string" && loadedFile.trim()) setText("runningFile", loadedFile.trim());
      else if (!$("runningFile").textContent) setText("runningFile", "File not recorded");
      if (R.data && R.data.running_now) R.data.running_now.state = paused ? "paused" : "running";
    } else if (R.data) {
      R.data.running_now = null;
    }
  }
}
async function refreshOverviewOnce() {
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), 15000);
  try {
    const response = await request(api("overview"), { signal: controller.signal });
    if (needsLogin(response) || !response.ok) return;
    const data = await response.json();
    applyLiveStatus(data.status && data.status.state, data.loaded_file);
  } catch { /* ignore transient reconnect fetch errors */ } finally {
    clearTimeout(timeoutId);
  }
}
function onTelemetryUpdate() {
  // Debounced: a busy machine writes many events; refresh report/history at most every 10 s.
  if (liveTimer) return;
  const wait = Math.max(0, 10000 - (Date.now() - lastLive));
  liveTimer = setTimeout(() => {
    liveTimer = null;
    lastLive = Date.now();
    if (!document.hidden && currentPage() === "report" && R.to >= todayIso()) loadReport({ quiet: true });
  }, wait);
}
let wsBackoffMs = 2000, wsTimer = null, wsReconnect = false;
function scheduleReconnect() {
  if (wsTimer) return;
  wsReconnect = true;
  const delay = wsBackoffMs + Math.random() * 3000;
  wsBackoffMs = Math.min(60000, wsBackoffMs * 2);
  wsTimer = setTimeout(() => { wsTimer = null; connectLive(); }, delay);
}
function connectLive() {
  const scheme = location.protocol === "https:" ? "wss" : "ws";
  try {
    // Name the machine even when it came from storage: without it the server
    // would send the live status of the account's default machine.
    const params = new URLSearchParams(location.search);
    if (deviceParam) params.set("device_id", deviceParam);
    const query = params.toString();
    const socket = new WebSocket(`${scheme}://${location.host}/ws${query ? "?" + query : ""}`);
    socket.onopen = () => {
      wsBackoffMs = 2000;
      if (wsReconnect) { wsReconnect = false; refreshOverviewOnce(); }
    };
    socket.onmessage = (event) => {
      try {
        const msg = JSON.parse(event.data);
        if (msg.type === "customer_telemetry_update") {
          applyLiveStatus(msg.status, msg.loaded_file);
          onTelemetryUpdate();
        }
      } catch { /* ignore */ }
    };
    socket.onclose = () => scheduleReconnect();
    socket.onerror = () => socket.close();
  } catch {
    scheduleReconnect();
  }
}

// ---------------------------------------------------------------- phone/tablet menu
// On laptops the same links sit in the header and the button is hidden (app.css).
function setMenu(open) {
  $("headerMenu").classList.toggle("is-open", open);
  $("menuButton").setAttribute("aria-expanded", String(open));
}
$("menuButton").addEventListener("click", () => setMenu(!$("headerMenu").classList.contains("is-open")));
document.addEventListener("click", (event) => { if (!event.target.closest("#headerMenu, #menuButton")) setMenu(false); });
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || !$("headerMenu").classList.contains("is-open")) return;
  setMenu(false);
  $("menuButton").focus();
});
addEventListener("pageshow", () => setMenu(false));   // closed again after the browser's Back button

// ---------------------------------------------------------------- wire up
document.querySelectorAll("[data-period]").forEach((button) => button.addEventListener("click", () => choosePeriod(button.dataset.period)));
for (const id of ["fromDate", "toDate"]) $(id).addEventListener("change", onDateChange);
function guardDownload(event) {
  if (!R.valid) { event.preventDefault(); return; }
  toast("Download started");
}
$("downloadPdf").addEventListener("click", guardDownload);
$("downloadCsv").addEventListener("click", guardDownload);
$("moreJobs").addEventListener("click", () => { R.allRuns = !R.allRuns; if (R.data) renderJobs(R.data); });
if ($("mobileJobsToggle")) $("mobileJobsToggle").addEventListener("click", () => $("moreJobs").click());

document.querySelectorAll("[data-log-range]").forEach((button) => button.addEventListener("click", () => {
  L.range = button.dataset.logRange;
  setPressed("rangeButtons", "logRange", L.range);
  const custom = L.range === "custom";
  $("logsCustomDates").hidden = !custom;
  $("logsFrom").disabled = $("logsTo").disabled = $("applyLogs").disabled = !custom;
  if (custom) { $("logsFrom").focus(); updateLogsDownload(); } else { L.cursor = null; loadLogs(); }
}));
document.querySelectorAll("[data-severity]").forEach((button) => button.addEventListener("click", () => {
  L.severity = button.dataset.severity;
  setPressed("eventButtons", "severity", L.severity);
  L.cursor = null;
  loadLogs();
}));
$("applyLogs").addEventListener("click", () => {
  if (!customLogsValid()) { logsError("Choose a From time before the To time."); return; }
  L.cursor = null;
  loadLogs();
});
$("refreshLogs").addEventListener("click", () => { L.cursor = null; loadLogs(); });
$("loadMore").addEventListener("click", () => loadLogs(true));
$("downloadLogs").addEventListener("click", (event) => {
  if (L.range === "custom" && !customLogsValid()) { event.preventDefault(); logsError("Choose a From time before the To time."); return; }
  toast("Download started");
});

[R.from, R.to] = presetRange(R.period);
updateDownloadLinks();
$("fromDate").max = $("toDate").max = todayIso();
$("logsFrom").max = $("logsTo").max = todayIso();
setPressed("periodButtons", "period", R.period);
setPressed("rangeButtons", "logRange", L.range);
setPressed("eventButtons", "severity", L.severity);
addEventListener("hashchange", route);
document.addEventListener("visibilitychange", () => {
  if (document.hidden) { clearTimeout(R.timer); return; }
  if (currentPage() === "report" && R.to >= todayIso()) loadReport({ quiet: true });
});
connectLive();
route();
initMachinePicker();

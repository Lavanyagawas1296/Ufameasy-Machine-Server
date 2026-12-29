"use strict";

const $ = (id) => document.getElementById(id);
let companies = [];
let devices = [];
let users = [];
let myUserId = null;

const ROLE_LABELS = {
  super_admin: "Super admin", operator: "Staff operator", customer_admin: "Organisation admin",
  customer_operator: "Operator", customer_viewer: "Viewer",
};

let bannerTimer = null;
// One message at a time. Errors stay longer than successes, and every message
// can be closed; the banner sits under the top bar so it is seen when scrolled.
function banner(message, isError = false) {
  const node = $("banner");
  node.replaceChildren(document.createTextNode(message));
  const close = document.createElement("button");
  close.type = "button";
  close.className = "banner-close";
  close.setAttribute("aria-label", "Close message");
  close.textContent = "✕";
  close.addEventListener("click", hideBanner);
  node.append(close);
  node.classList.toggle("is-error", isError);
  node.hidden = false;
  clearTimeout(bannerTimer);
  bannerTimer = setTimeout(hideBanner, isError ? 10000 : 6000);
}
function hideBanner() {
  clearTimeout(bannerTimer);
  $("banner").hidden = true;
}

async function api(path, options = {}) {
  let res;
  try {
    res = await fetch(`/api/admin${path}`, {
      credentials: "same-origin",
      headers: options.body ? { "Content-Type": "application/json" } : undefined,
      ...options,
    });
  } catch { throw new Error("Could not reach the server. Check your connection and try again."); }
  if (res.status === 401) { location.href = "/login"; throw new Error("unauthenticated"); }
  const text = await res.text();
  let body = null;
  try { body = text ? JSON.parse(text) : null; } catch { /* a proxy or crash page, not JSON */ }
  if (!res.ok) {
    const detail = body && body.detail;
    // Validation errors arrive as a list.
    throw new Error(Array.isArray(detail) ? detail.map((d) => d.msg).join("; ")
      : detail || `The server could not do that (HTTP ${res.status}). Try again in a moment.`);
  }
  return body;
}

const fmtDate = (iso) => {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString("en-GB", { timeZone: "Asia/Kolkata" });
};
const companyName = (id) => {
  if (id === null || id === undefined) return "—";
  const match = companies.find((c) => c.company_id === id);
  return match ? match.name : `#${id}`;
};
function cell(text, className) {
  const td = document.createElement("td");
  td.textContent = text;
  if (className) td.className = className;
  return td;
}
// An on/off switch in a table cell: green when on, red when off. onToggle gets
// the new state; without one the switch only shows the state. The tip sits on
// the wrapper because a disabled button gets no mouse events.
function switchCell(on, label, tip, onToggle, note) {
  const td = document.createElement("td");
  const wrap = document.createElement("div");
  wrap.className = "switch-cell";
  if (tip) wrap.dataset.tip = tip;
  const sw = document.createElement("button");
  sw.type = "button";
  sw.className = on ? "switch is-on" : "switch";
  sw.setAttribute("role", "switch");
  sw.setAttribute("aria-checked", String(on));
  sw.setAttribute("aria-label", label);
  if (onToggle) {
    sw.addEventListener("click", async () => {
      sw.disabled = true;
      sw.classList.add("is-busy");
      try { await onToggle(!on); } finally { sw.disabled = false; sw.classList.remove("is-busy"); }
    });
  } else sw.disabled = true;
  wrap.append(sw);
  if (note) {
    const span = document.createElement("span");
    span.className = "switch-note";
    span.textContent = note;
    wrap.append(span);
  }
  td.append(wrap);
  return td;
}
function emptyRow(tbody, colspan, message) {
  const tr = document.createElement("tr");
  const td = document.createElement("td");
  td.colSpan = colspan;
  td.className = "empty";
  td.textContent = message;
  tr.append(td);
  tbody.append(tr);
}

// ------------------------------------------------------------------ rendering
function renderMachines() {
  const tbody = $("machineRows");
  tbody.replaceChildren();
  if (!devices.length) { emptyRow(tbody, 7, "No machines registered yet."); return; }
  for (const d of devices) {
    const tr = document.createElement("tr");
    tr.append(cell(d.name || d.device_id));
    tr.append(cell(d.device_id, "mono"));
    tr.append(cell(companyName(d.company_id)));
    tr.append(cell(d.site_name || "—"));
    const enabled = d.status !== "suspended";
    tr.append(switchCell(enabled, `${d.name || d.device_id} enabled`,
      enabled ? "On: data from this machine is accepted. Switch off to stop accepting it; its history is kept."
        : "Off: data from this machine is refused. Switch on to accept it again.",
      (next) => setMachineEnabled(d.device_id, next)));
    // last_seen is NULL until the machine first reports: that is the difference
    // between "never connected" and "connected before, quiet now".
    tr.append(cell(d.last_seen ? fmtDate(d.last_seen) : "Waiting for first connection"));

    const actions = document.createElement("td");
    const rotate = document.createElement("button");
    rotate.type = "button";
    rotate.className = "link";
    rotate.textContent = "Rotate password";
    rotate.addEventListener("click", () => rotateMachinePassword(d.device_id));
    const edit = document.createElement("button");
    edit.type = "button";
    edit.className = "link";
    edit.textContent = "Rename / move";
    edit.addEventListener("click", () => editMachine(d));
    edit.dataset.tip = "Change the machine's name, organisation or site.";
    rotate.dataset.tip = "Issue a new password. The current one stops working immediately.";
    actions.append(edit, rotate);
    tr.append(actions);
    tbody.append(tr);
  }
}

function companyMatches(c) {
  const search = $("companySearch").value.trim().toLowerCase();
  const status = $("companyStatusFilter").value;
  const dashboards = $("companyDashboardFilter").value;
  const active = c.is_active !== 0;
  return c.name.toLowerCase().includes(search)
    && (status === "" || (status === "active" && active) || (status === "suspended" && !active)
      || (status === "over" && (c.active_users ?? 0) > (c.max_users ?? 10)))
    && (dashboards === "" || (c.dashboards || "main") === dashboards);
}

function renderCompanies() {
  const tbody = $("companyRows");
  tbody.replaceChildren();
  const shown = companies.filter(companyMatches);
  $("companyCount").textContent = shown.length === companies.length ? "" : `${shown.length} of ${companies.length}`;
  if (!shown.length) {
    emptyRow(tbody, 6, companies.length ? "No organisations match." : "No organisations yet.");
    return;
  }
  for (const c of shown) {
    const tr = document.createElement("tr");
    tr.append(cell(c.name));
    tr.append(cell(String(devices.filter((d) => d.company_id === c.company_id).length)));
    // Seats: active accounts (company admin included) against the limit.
    const seats = cell(`${c.active_users ?? 0} / ${c.max_users ?? 10} `);
    const over = (c.active_users ?? 0) - (c.max_users ?? 10);
    if (over > 0) {
      const warning = document.createElement("span");
      warning.className = "pill pill-over";
      warning.textContent = `${over} over`;
      warning.dataset.tip = `Raise the limit, or deactivate ${countUsers(over)}. Until then no user can be added.`;
      seats.append(warning);
    }
    const limit = document.createElement("button");
    limit.type = "button";
    limit.className = "link";
    limit.textContent = "Change";
    limit.dataset.tip = "Set the maximum number of active users. It cannot be lower than the current number.";
    limit.addEventListener("click", () => setCompanyLimit(c));
    seats.append(limit);
    tr.append(seats);
    const active = c.is_active !== 0;
    tr.append(switchCell(active, `${c.name} active`,
      active ? "On: this organisation's users can log in. Switch off to log them all out and block access; its machines keep sending data."
        : "Off: this organisation is suspended. Switch on to let its users log in again.",
      (next) => setCompanyActive(c, next)));
    tr.append(cell(fmtDate(c.created_at)));
    // Which dashboards this organisation's users get. Applies immediately.
    const td = document.createElement("td");
    const select = document.createElement("select");
    select.className = "dash-select";
    select.name = `dashboards_${c.company_id}`;
    select.setAttribute("aria-label", `Dashboards for ${c.name}`);
    for (const [value, label] of DASHBOARD_OPTIONS) select.append(new Option(label, value));
    select.value = c.dashboards || "main";
    select.addEventListener("change", () => setCompanyDashboards(c, select));
    td.append(select);
    tr.append(td);
    tbody.append(tr);
  }
}

const DASHBOARD_OPTIONS = [
  ["main", "Main dashboard"],
  ["customer", "Consumer dashboard"],
  ["both", "Both"],
];
$("companyDashboardFilter").append(new Option("All", ""),
  ...DASHBOARD_OPTIONS.map(([value, label]) => new Option(label, value)));
$("companySearch").addEventListener("input", () => renderCompanies());
$("companyStatusFilter").addEventListener("change", () => renderCompanies());
$("companyDashboardFilter").addEventListener("change", () => renderCompanies());

const DASHBOARD_CONFIRM = {
  main: "gets the main dashboard only.",
  customer: "gets the consumer dashboard only.\n\nIts users lose the machine dashboard, including live control of machines.",
  both: "gets both dashboards.",
};

async function changeCompany(company, changes, done) {
  try {
    await api(`/companies/${company.company_id}`, { method: "PATCH", body: JSON.stringify(changes) });
    banner(done);
    await load();
  } catch (err) { banner(String(err.message), true); }
}

const countUsers = (n) => `${n} user${n === 1 ? "" : "s"}`;

function setCompanyLimit(company) {
  const raw = prompt(`User limit for ${company.name} (active accounts, company admin included):`,
    String(company.max_users ?? 10));
  if (raw === null) return;
  const value = Number(raw.trim());
  if (!Number.isInteger(value) || value < 1 || value > 10000) { alert("Enter a whole number from 1 to 10000."); return; }
  saveCompanyLimit(company, value);
}

async function saveCompanyLimit(company, value) {
  try {
    await api(`/companies/${company.company_id}`, { method: "PATCH", body: JSON.stringify({ max_users: value }) });
    banner(`${company.name} may now have ${countUsers(value)}.`);
  } catch (err) {
    // Lower than its current users: the server says how many to remove first.
    alert(err.message);
  }
  await load().catch((err) => banner(String(err.message), true));
}

function setCompanyActive(company, isActive) {
  const question = isActive
    ? `Restore ${company.name}? Its users can sign in again.`
    : `Suspend ${company.name}?\n\nNone of its users can sign in, and anyone signed in is cut off. Its machines keep sending data.`;
  if (!confirm(question)) return;
  return changeCompany(company, { is_active: isActive }, `${company.name} ${isActive ? "restored" : "suspended"}.`);
}

async function setCompanyDashboards(company, select) {
  if (!confirm(`${company.name} ${DASHBOARD_CONFIRM[select.value]}`)) {
    select.value = company.dashboards;
    return;
  }
  try {
    await api(`/companies/${company.company_id}/dashboards`,
      { method: "PUT", body: JSON.stringify({ dashboards: select.value }) });
    // Said aloud: with a dashboard filter on, the row may now leave the list.
    banner(`Dashboards changed for ${company.name}.`);
    await load();
  } catch (err) {
    select.value = company.dashboards;
    banner(String(err.message), true);
  }
}

function renderUsers() {
  const tbody = $("userRows");
  tbody.replaceChildren();
  const filter = $("userCompanyFilter").value;
  // Grouped by organisation (internal staff first), then by username.
  const shown = users
    .filter((u) => filter === "" || String(u.company_id ?? "staff") === filter)
    .sort((a, b) => (a.company_id === null ? "" : companyName(a.company_id))
      .localeCompare(b.company_id === null ? "" : companyName(b.company_id))
      || a.username.localeCompare(b.username));
  if (!shown.length) { emptyRow(tbody, 6, "No users yet."); return; }
  for (const u of shown) {
    const tr = document.createElement("tr");
    tr.append(cell(u.username));
    tr.append(cell(ROLE_LABELS[u.role] || u.role));
    tr.append(cell(companyName(u.company_id)));
    // Unlocked can also mean deactivated before the lock existed, or a staff
    // account: say only what is known.
    const locked = !u.is_active && u.locked_by_admin;
    tr.append(switchCell(Boolean(u.is_active), `${u.username} active`,
      u.is_active ? "On: this user can log in. Switch off to log them out and block access; the account and its history are kept."
        : locked ? "Off and locked: you deactivated this account, so the organisation admin cannot change it. Switch on to allow login again."
          : "Off: this user cannot log in. Switch on to allow login again.",
      (next) => setActive(u, next), locked ? "🔒" : ""));
    tr.append(cell(fmtDate(u.last_login_at)));

    const actions = document.createElement("td");
    const reset = document.createElement("button");
    reset.type = "button";
    reset.className = "link";
    reset.textContent = "Reset password";
    reset.addEventListener("click", () => resetPassword(u));
    reset.dataset.tip = "Set a new password. The user is logged out on all devices.";
    actions.append(reset);
    // The server refuses deleting your own account, so it is not offered.
    if (u.user_id !== myUserId) {
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "link danger";
      remove.textContent = "Delete";
      remove.dataset.tip = "Delete the account permanently. Machine data and history are kept.";
      remove.addEventListener("click", () => openDeleteUser(u));
      actions.append(remove);
    }
    tr.append(actions);
    tbody.append(tr);
  }
}

function fillUserFilter() {
  const select = $("userCompanyFilter");
  const previous = select.value;
  select.replaceChildren(new Option("All organisations", ""), new Option("Internal staff", "staff"));
  for (const c of companies) select.append(new Option(c.name, String(c.company_id)));
  select.value = [...select.options].some((o) => o.value === previous) ? previous : "";
}
$("userCompanyFilter").addEventListener("change", () => renderUsers());

function fillCompanySelects() {
  for (const select of document.querySelectorAll('select[name="company_id"]')) {
    const blank = select.closest("#userForm") !== null;
    const previous = select.value;
    select.replaceChildren();
    if (blank) select.append(new Option("— none (internal staff) —", ""));
    for (const c of companies) select.append(new Option(c.name, String(c.company_id)));
    if (previous) select.value = previous;
  }
}

// -------------------------------------------------------------------- actions
function randomPassword() {
  // Unambiguous characters only: these get read aloud and retyped by hand.
  const alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789";
  const bytes = crypto.getRandomValues(new Uint32Array(16));
  return Array.from(bytes, (n) => alphabet[n % alphabet.length]).join("");
}

let pwTarget = null;

function resetPassword(user) {
  pwTarget = user;
  $("pwUser").textContent = user.username;
  $("pwValue").value = "";
  $("pwDialog").showModal();
  $("pwValue").focus();
}

$("pwGenerate").addEventListener("click", () => { $("pwValue").value = randomPassword(); });
$("pwCancel").addEventListener("click", () => { $("pwDialog").close(); });
$("pwCopy").addEventListener("click", async () => {
  const value = $("pwValue").value;
  if (!value) return;
  try { await navigator.clipboard.writeText(value); banner("Password copied to the clipboard."); }
  catch { banner("Could not copy — select the field and copy it by hand.", true); }
});

$("pwForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  const password = $("pwValue").value;
  if (password.length < 10) { banner("Password must be at least 10 characters.", true); return; }
  const user = pwTarget;
  try {
    await api(`/users/${user.user_id}`, { method: "PATCH", body: JSON.stringify({ password }) });
    $("pwDialog").close();
    banner(`Password updated for ${user.username}. Give it to them now; it cannot be viewed later.`);
  } catch (err) { banner(String(err.message), true); }
});

async function setActive(user, isActive) {
  if (!isActive && user.company_id !== null && !confirm(
    `Deactivate ${user.username}?\n\nTheir organisation admin will not be able to reactivate or change this account. Only you can.`)) return;
  try {
    await api(`/users/${user.user_id}`, { method: "PATCH", body: JSON.stringify({ is_active: isActive }) });
    banner(`${user.username} ${isActive ? "activated" : "deactivated"}.`);
    await load();
  } catch (err) { banner(String(err.message), true); }
}

let deleteTarget = null;

function openDeleteUser(user) {
  deleteTarget = user;
  $("deleteUser").textContent = user.username;
  const lastAdmin = user.role === "customer_admin" && user.is_active && !users.some((u) =>
    u.user_id !== user.user_id && u.role === "customer_admin" && u.is_active && u.company_id === user.company_id);
  $("deleteLastAdmin").hidden = !lastAdmin;
  $("deleteLastAdmin").textContent = lastAdmin
    ? `This is the only active admin of ${companyName(user.company_id)}. Without one, only a super admin can manage its users.` : "";
  $("deleteConfirm").value = "";
  $("deleteSubmit").disabled = true;
  $("deleteDialog").showModal();
  $("deleteConfirm").focus();
}

const deleteConfirmed = () => $("deleteConfirm").value.trim() === deleteTarget.username.trim();
$("deleteConfirm").addEventListener("input", () => { $("deleteSubmit").disabled = !deleteConfirmed(); });
$("deleteCancel").addEventListener("click", () => $("deleteDialog").close());
$("deleteForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  if ($("deleteSubmit").disabled || !deleteConfirmed()) return;
  $("deleteSubmit").disabled = true;  // one request, however often it is clicked
  const user = deleteTarget;
  try {
    await api(`/users/${user.user_id}`, { method: "DELETE" });
    banner(`${user.username} deleted.`);
  } catch (err) { banner(String(err.message), true); }
  // Closed on an error too: the message is behind the dialog.
  // Unless it was closed meanwhile and now asks about someone else.
  if (deleteTarget === user) $("deleteDialog").close();
  await load().catch((err) => banner(String(err.message), true));
});

function formValues(form) {
  const data = {};
  for (const [key, raw] of new FormData(form).entries()) {
    const value = String(raw).trim();
    if (value === "") continue;
    data[key] = key === "company_id" ? Number(value) : value;
  }
  return data;
}

function wireForm(formId, buttonId, submit) {
  const form = $(formId);
  $(buttonId).addEventListener("click", () => {
    form.hidden = !form.hidden;
    if (!form.hidden) { hideBanner(); form.querySelector("input, select").focus(); }
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      await submit(formValues(form));
      form.reset();
      form.hidden = true;
      await load();
    } catch (err) { banner(String(err.message), true); }
  });
  for (const cancel of form.querySelectorAll("[data-close]")) {
    cancel.addEventListener("click", () => { form.reset(); form.hidden = true; });
  }
}

// A machine password is shown exactly once: only its hash is kept. The server
// adds the machine's broker login by itself, so there is nothing to run anywhere.
function showMachinePassword({ device_id: id, password, machine_host: machineHost }) {
  const host = machineHost || "<VPS Tailscale IP>";
  $("secretDevice").value = id;
  $("secretPassword").value = password;
  $("secretValue").value = [
    `UFAMEASY_DEVICE_ID=${id}`,
    `UFAMEASY_DEVICE_PASSWORD=${password}`,
    `UFAMEASY_CLOUD_URL=http://${host}:8080`,
    `UFAMEASY_MQTT_HOST=${host}`,
    "UFAMEASY_MQTT_PORT=1883",
    `UFAMEASY_MQTT_USERNAME=${id}`,
    `UFAMEASY_MQTT_PASSWORD=${password}`,
  ].join("\n");
  $("secretCopied").textContent = "";
  $("secretDialog").querySelector("details").open = false;
  $("secretDialog").showModal();
}

// The console is normally opened over plain http on Tailscale, where the
// clipboard API does not exist, so fall back to selecting the text.
async function copyField(field) {
  try { await navigator.clipboard.writeText(field.value); }
  catch {
    field.select();
    if (!document.execCommand("copy")) return;
  }
  $("secretCopied").textContent = "Copied.";
}
for (const button of $("secretDialog").querySelectorAll("[data-copy]")) {
  button.addEventListener("click", () => copyField($(button.dataset.copy)));
}
$("secretClose").addEventListener("click", () => $("secretDialog").close());
// Nothing is left in the page once the box is closed, Esc included.
$("secretDialog").addEventListener("close", () => {
  for (const id of ["secretDevice", "secretPassword", "secretValue"]) $(id).value = "";
  $("secretCopied").textContent = "";
});

async function rotateMachinePassword(deviceId) {
  if (!confirm(`Issue a new password for ${deviceId}?\n\nThe old one stops working, so the machine PC must be updated.`)) return;
  try {
    const issued = await api(`/devices/${encodeURIComponent(deviceId)}/credentials/rotate`, { method: "POST" });
    showMachinePassword(issued);
  } catch (err) { banner(String(err.message), true); }
}

async function setMachineEnabled(deviceId, enabled) {
  if (!enabled && !confirm(`Disable ${deviceId}?\n\nIts uploads are refused. Its MQTT account on the broker is not blocked.`)) return;
  try {
    await api(`/devices/${encodeURIComponent(deviceId)}`, {
      method: "PATCH", body: JSON.stringify({ enabled }),
    });
    banner(`${deviceId} is now ${enabled ? "enabled" : "disabled"}.`);
    await load();
  } catch (err) { banner(String(err.message), true); }
}

let editTarget = null;

function editMachine(device) {
  editTarget = device;
  $("editDevice").textContent = device.device_id;
  $("editName").value = device.name || device.device_id;
  $("editSite").value = device.site_name || "Main Site";
  fillCompanySelects();
  $("editCompany").value = device.company_id === null ? "" : String(device.company_id);
  $("editDialog").showModal();
}

$("editCancel").addEventListener("click", () => $("editDialog").close());
$("editForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  const d = editTarget;
  const path = `/devices/${encodeURIComponent(d.device_id)}`;
  const name = $("editName").value.trim();
  const site = $("editSite").value.trim() || "Main Site";
  const companyId = Number($("editCompany").value);
  const moved = companyId !== d.company_id;
  if (moved && !confirm(`Move ${d.device_id} to ${companyName(companyId)}?\n\n`
      + `${companyName(companyId)} will see the machine's whole history, and its current organisation loses access.`)) return;
  try {
    if (name && name !== d.name) await api(path, { method: "PATCH", body: JSON.stringify({ name }) });
    if (moved || site !== d.site_name) {
      await api(`${path}/assignment`, { method: "PUT", body: JSON.stringify({ company_id: companyId, site }) });
    }
    $("editDialog").close();
    banner(`${d.device_id} saved.`);
    await load();
  } catch (err) { $("editDialog").close(); banner(String(err.message), true); }
});

// ----------------------------------------------------------------- bootstrap
async function load() {
  [companies, devices, users] = await Promise.all([
    api("/companies"), api("/devices"), api("/users"),
  ]);
  fillCompanySelects();
  renderMachines();
  renderCompanies();
  fillUserFilter();
  renderUsers();
}

for (const tab of document.querySelectorAll(".tab")) {
  tab.addEventListener("click", () => {
    for (const other of document.querySelectorAll(".tab")) other.classList.toggle("is-active", other === tab);
    for (const panel of document.querySelectorAll(".panel")) panel.hidden = panel.id !== `tab-${tab.dataset.tab}`;
  });
}

wireForm("machineForm", "addMachineBtn", async (data) => {
  const created = await api("/devices", { method: "POST", body: JSON.stringify(data) });
  showMachinePassword(created);
  return created;
});
wireForm("companyForm", "addCompanyBtn", async (data) => {
  await api("/companies", { method: "POST", body: JSON.stringify(data) });
  // Show the new organisation, whatever was being searched for.
  for (const id of ["companySearch", "companyStatusFilter", "companyDashboardFilter"]) $(id).value = "";
});
wireForm("userForm", "addUserBtn", (data) =>
  api("/users", { method: "POST", body: JSON.stringify(data) }));

// Spaces in a username are legal but a frequent cause of failed logins.
$("userForm").querySelector('input[name="username"]').addEventListener("input", (event) => {
  $("userNameHint").textContent = event.target.value.includes(" ")
    ? "This username contains a space, which is easy to mistype at login."
    : "At least 3 characters. Avoid spaces.";
});

fetch("/api/me", { credentials: "same-origin" })
  .then((r) => (r.ok ? r.json() : null))
  .then((me) => {
    if (!me) return;
    $("who").textContent = `${me.display_name || me.username} (${ROLE_LABELS[me.role] || me.role})`;
    myUserId = me.user_id;
    if (users.length) renderUsers();  // the list may have arrived first
  })
  .catch(() => {});

load().catch((err) => banner(`Could not load administration data: ${err.message}`, true));

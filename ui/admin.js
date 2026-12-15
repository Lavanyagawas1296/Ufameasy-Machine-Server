"use strict";

const $ = (id) => document.getElementById(id);
let companies = [];
let devices = [];
let users = [];

function banner(message, isError = false) {
  const node = $("banner");
  node.textContent = message;
  node.classList.toggle("is-error", isError);
  node.hidden = false;
  if (!isError) setTimeout(() => { node.hidden = true; }, 6000);
}

async function api(path, options = {}) {
  const res = await fetch(`/api/admin${path}`, {
    credentials: "same-origin",
    headers: options.body ? { "Content-Type": "application/json" } : undefined,
    ...options,
  });
  if (res.status === 401) { location.href = "/login"; throw new Error("unauthenticated"); }
  const text = await res.text();
  const body = text ? JSON.parse(text) : null;
  if (!res.ok) throw new Error((body && body.detail) || `HTTP ${res.status}`);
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
function pill(text, kind) {
  const td = document.createElement("td");
  const span = document.createElement("span");
  span.className = `pill pill-${kind}`;
  span.textContent = text;
  td.append(span);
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
    tr.append(enabled ? pill("yes", "active") : pill("no", "none"));
    // last_seen is NULL until the machine first reports: that is the difference
    // between "never connected" and "connected before, quiet now".
    tr.append(cell(d.last_seen ? fmtDate(d.last_seen) : "Waiting for first connection"));

    const actions = document.createElement("td");
    const rotate = document.createElement("button");
    rotate.type = "button";
    rotate.className = "link";
    rotate.textContent = "Rotate password";
    rotate.addEventListener("click", () => rotateMachinePassword(d.device_id));
    const suspend = document.createElement("button");
    suspend.type = "button";
    suspend.className = "link";
    suspend.textContent = enabled ? "Disable" : "Enable";
    suspend.addEventListener("click", () => setMachineEnabled(d.device_id, !enabled));
    const edit = document.createElement("button");
    edit.type = "button";
    edit.className = "link";
    edit.textContent = "Rename / move";
    edit.addEventListener("click", () => editMachine(d));
    actions.append(edit, rotate, suspend);
    tr.append(actions);
    tbody.append(tr);
  }
}

function renderCompanies() {
  const tbody = $("companyRows");
  tbody.replaceChildren();
  if (!companies.length) { emptyRow(tbody, 5, "No organisations yet."); return; }
  for (const c of companies) {
    const tr = document.createElement("tr");
    tr.append(cell(c.name));
    tr.append(cell(String(devices.filter((d) => d.company_id === c.company_id).length)));
    tr.append(cell(String(users.filter((u) => u.company_id === c.company_id).length)));
    tr.append(cell(fmtDate(c.created_at)));
    // Which dashboards this organisation's users get. Applies immediately.
    const td = document.createElement("td");
    const select = document.createElement("select");
    select.className = "dash-select";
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
const DASHBOARD_CONFIRM = {
  main: "gets the main dashboard only.",
  customer: "gets the consumer dashboard only.\n\nIts users lose the machine dashboard, including live control of machines.",
  both: "gets both dashboards.",
};

async function setCompanyDashboards(company, select) {
  if (!confirm(`${company.name} ${DASHBOARD_CONFIRM[select.value]}`)) {
    select.value = company.dashboards;
    return;
  }
  try {
    await api(`/companies/${company.company_id}/dashboards`,
      { method: "PUT", body: JSON.stringify({ dashboards: select.value }) });
    await load();
  } catch (err) {
    select.value = company.dashboards;
    banner(String(err.message), true);
  }
}

function renderUsers() {
  const tbody = $("userRows");
  tbody.replaceChildren();
  if (!users.length) { emptyRow(tbody, 6, "No users yet."); return; }
  for (const u of users) {
    const tr = document.createElement("tr");
    tr.append(cell(u.username));
    tr.append(cell(u.role, "mono"));
    tr.append(cell(companyName(u.company_id)));
    tr.append(u.is_active ? pill("yes", "active") : pill("no", "none"));
    tr.append(cell(fmtDate(u.last_login_at)));

    const actions = document.createElement("td");
    const reset = document.createElement("button");
    reset.type = "button";
    reset.className = "link";
    reset.textContent = "Reset password";
    reset.addEventListener("click", () => resetPassword(u));
    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "link";
    toggle.textContent = u.is_active ? "Deactivate" : "Activate";
    toggle.addEventListener("click", () => setActive(u, !u.is_active));
    actions.append(reset, toggle);
    tr.append(actions);
    tbody.append(tr);
  }
}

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
    banner(`Password updated for ${user.username}. Send it to them now — it is not stored anywhere readable.`);
  } catch (err) { banner(String(err.message), true); }
});

async function setActive(user, isActive) {
  try {
    await api(`/users/${user.user_id}`, { method: "PATCH", body: JSON.stringify({ is_active: isActive }) });
    banner(`${user.username} ${isActive ? "activated" : "deactivated"}.`);
    await load();
  } catch (err) { banner(String(err.message), true); }
}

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
    if (!form.hidden) form.querySelector("input, select").focus();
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
wireForm("companyForm", "addCompanyBtn", (data) =>
  api("/companies", { method: "POST", body: JSON.stringify(data) }));
wireForm("userForm", "addUserBtn", (data) =>
  api("/users", { method: "POST", body: JSON.stringify(data) }));

// Spaces in a username are legal but a frequent cause of failed logins.
$("userForm").querySelector('input[name="username"]').addEventListener("input", (event) => {
  $("userNameHint").textContent = event.target.value.includes(" ")
    ? "This username contains a space — it will be easy to mistype at login."
    : "Avoid spaces: they are easy to mistype at login.";
});

fetch("/api/me", { credentials: "same-origin" })
  .then((r) => (r.ok ? r.json() : null))
  .then((me) => { if (me) $("who").textContent = `${me.display_name || me.username} (${me.role})`; })
  .catch(() => {});

load().catch((err) => banner(`Could not load administration data: ${err.message}`, true));

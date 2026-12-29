"use strict";

// The organisation admin's console. Every call goes to /api/org, which the
// server limits to the admin's own company.
const $ = (id) => document.getElementById(id);
const ROLE_LABELS = { customer_viewer: "Viewer", customer_operator: "Operator", customer_admin: "Admin" };
let users = [];
// /api/org: seats used and allowed, and who to contact (the provider).
let org = { active_users: 0, max_users: 10, provider: "your provider" };
let machines = [];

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
  const res = await fetch(`/api/org${path}`, {
    credentials: "same-origin",
    headers: options.body ? { "Content-Type": "application/json" } : undefined,
    ...options,
  });
  if (res.status === 401) { location.href = "/login"; throw new Error("unauthenticated"); }
  const text = await res.text();
  const body = text ? JSON.parse(text) : null;
  if (!res.ok) {
    const detail = body && body.detail;
    throw new Error(Array.isArray(detail) ? detail.map((d) => d.msg).join("; ") : (detail || `HTTP ${res.status}`));
  }
  return body;
}

const fmtDate = (iso) => {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString("en-GB", { timeZone: "Asia/Kolkata" });
};
const machineName = (id) => (machines.find((m) => m.device_id === id) || {}).name || id;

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
function linkButton(text, onClick, tip) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "link";
  button.textContent = text;
  if (tip) button.dataset.tip = tip;
  button.addEventListener("click", onClick);
  return button;
}
function emptyRow(tbody, colspan, message) {
  const tr = document.createElement("tr");
  const td = cell(message, "empty");
  td.colSpan = colspan;
  tr.append(td);
  tbody.append(tr);
}
function randomPassword() {
  // Unambiguous characters only: these get read aloud and retyped by hand.
  const alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789";
  return Array.from(crypto.getRandomValues(new Uint32Array(14)), (n) => alphabet[n % alphabet.length]).join("");
}

// ------------------------------------------------------- machine selection
// "All machines" or a chosen list, the same block in the add form and the edit dialog.
function buildMachinePicker(fieldset, allDevices, selected) {
  fieldset.replaceChildren();
  const legend = document.createElement("legend");
  legend.textContent = "Machines this user may use";
  const name = `${fieldset.id}-mode`;
  const radio = (value, text, checked) => {
    const label = document.createElement("label");
    label.className = "check";
    const input = document.createElement("input");
    input.type = "radio";
    input.name = name;
    input.value = value;
    input.checked = checked;
    label.append(input, document.createTextNode(text));
    return label;
  };
  const all = radio("all", "All machines of the organisation, including ones added later", allDevices);
  const some = radio("some", "Only these machines:", !allDevices);
  const list = document.createElement("div");
  list.className = "machine-list";
  for (const m of machines) {
    const label = document.createElement("label");
    label.className = "check";
    const box = document.createElement("input");
    box.type = "checkbox";
    box.name = `${name}_machine`;
    box.value = m.device_id;
    box.checked = selected.includes(m.device_id);
    label.append(box, document.createTextNode(`${m.name}${m.enabled ? "" : " (disabled)"}`));
    list.append(label);
  }
  if (!machines.length) list.textContent = "Your organisation has no machines yet.";
  list.hidden = allDevices;
  for (const input of [all, some].map((l) => l.querySelector("input"))) {
    input.addEventListener("change", () => { list.hidden = all.querySelector("input").checked; });
  }
  fieldset.append(legend, all, some, list);
}

function readMachinePicker(fieldset) {
  const allDevices = fieldset.querySelector('input[type="radio"][value="all"]').checked;
  const deviceIds = [...fieldset.querySelectorAll('input[type="checkbox"]:checked')].map((b) => b.value);
  if (!allDevices && !deviceIds.length) throw new Error("Choose at least one machine, or allow all machines.");
  return { all_devices: allDevices, device_ids: allDevices ? [] : deviceIds };
}

// ------------------------------------------------------------------- users
function renderUsers() {
  const tbody = $("userRows");
  tbody.replaceChildren();
  if (!users.length) { emptyRow(tbody, 6, "No users yet."); return; }
  for (const u of users) {
    const tr = document.createElement("tr");
    tr.append(cell(u.display_name ? `${u.username} (${u.display_name})` : u.username));
    tr.append(cell(ROLE_LABELS[u.role] || u.role));
    const isMember = u.role !== "customer_admin";
    tr.append(cell(!isMember || u.all_devices ? "All" : u.device_ids.map(machineName).join(", ") || "None"));
    const locked = isMember && u.locked_by_admin;
    const canToggle = isMember && !locked;
    tr.append(switchCell(Boolean(u.is_active), `${u.username} active`,
      locked ? `Off and locked: ${org.provider} deactivated this account. Only they can change it.`
        : !isMember ? `${u.is_active ? "On" : "Off"}: managed by your provider.`
          : u.is_active ? "On: this user can log in. Switch off to log them out and block access; the account is kept."
            : "Off: this user cannot log in. Switch on to allow login again.",
      canToggle ? (next) => setActive(u, next) : null, locked ? "🔒" : ""));
    tr.append(cell(fmtDate(u.last_login_at)));
    const actions = document.createElement("td");
    if (isMember && u.locked_by_admin) {
      // The provider's decision is final; the server refuses any change too.
      actions.textContent = `Disabled by ${org.provider}`;
      actions.className = "hint";
    } else if (isMember) {
      actions.append(
        linkButton("Edit", () => editUser(u), "Change the role, display name or machines."),
        linkButton("Reset password", () => resetPassword(u),
          "Set a new password. The user is logged out on all devices."),
      );
    } else {
      actions.textContent = "Managed by your provider";
      actions.className = "hint";
    }
    tr.append(actions);
    tbody.append(tr);
  }
}

async function setActive(user, isActive) {
  if (!isActive && !confirm(`Disable ${user.username}?\n\nThey are logged out and cannot log in until you enable them again.`)) return;
  try {
    await api(`/users/${user.user_id}`, { method: "PATCH", body: JSON.stringify({ is_active: isActive }) });
    banner(`${user.username} ${isActive ? "enabled" : "disabled"}.`);
    await load();
  } catch (err) { banner(err.message, true); }
}

let editTarget = null;
function editUser(user) {
  editTarget = user;
  $("editUser").textContent = user.username;
  $("editRole").value = user.role;
  $("editDisplay").value = user.display_name || "";
  buildMachinePicker($("editMachines"), user.all_devices, user.device_ids);
  $("editDialog").showModal();
}
$("editCancel").addEventListener("click", () => $("editDialog").close());
$("editForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    const body = { role: $("editRole").value, display_name: $("editDisplay").value.trim() || null,
                   ...readMachinePicker($("editMachines")) };
    await api(`/users/${editTarget.user_id}`, { method: "PATCH", body: JSON.stringify(body) });
    $("editDialog").close();
    banner(`${editTarget.username} saved.`);
    await load();
  } catch (err) { banner(err.message, true); }
});

let pwTarget = null;
function resetPassword(user) {
  pwTarget = user;
  $("pwUser").textContent = user.username;
  $("pwValue").value = "";
  $("pwDialog").showModal();
  $("pwValue").focus();
}
$("pwGenerate").addEventListener("click", () => { $("pwValue").value = randomPassword(); });
$("pwCancel").addEventListener("click", () => $("pwDialog").close());
$("pwForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  const password = $("pwValue").value;
  if (password.length < 10) { banner("Password must be at least 10 characters.", true); return; }
  try {
    await api(`/users/${pwTarget.user_id}`, { method: "PATCH", body: JSON.stringify({ password }) });
    $("pwDialog").close();
    banner(`Password changed for ${pwTarget.username}. Give it to them now; it cannot be viewed later.`);
  } catch (err) { banner(err.message, true); }
});

const userForm = $("userForm");
$("addUserBtn").addEventListener("click", () => {
  if (seatsFull()) {
    // Say why instead of opening a form the server would refuse.
    banner(limitMessage(), true);
    return;
  }
  hideBanner();
  userForm.hidden = !userForm.hidden;
  if (!userForm.hidden) {
    buildMachinePicker($("userMachines"), true, []);
    userForm.querySelector("input").focus();
  }
});
$("userGenerate").addEventListener("click", () => { userForm.elements.password.value = randomPassword(); });
userForm.querySelector("[data-close]").addEventListener("click", () => { userForm.reset(); userForm.hidden = true; });
userForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const f = userForm.elements;
  try {
    const body = {
      username: f.username.value.trim(),
      password: f.password.value,
      role: f.role.value,
      display_name: f.display_name.value.trim() || null,
      ...readMachinePicker($("userMachines")),
    };
    await api("/users", { method: "POST", body: JSON.stringify(body) });
    banner(`${body.username} created. Give them the username and password now; the password cannot be viewed later.`);
    userForm.reset();
    userForm.hidden = true;
    await load();
  } catch (err) { banner(err.message, true); }
});

// ---------------------------------------------------------------- machines
function renderMachines() {
  const tbody = $("machineRows");
  tbody.replaceChildren();
  if (!machines.length) { emptyRow(tbody, 5, "No machines yet. Your provider registers them."); return; }
  for (const m of machines) {
    const tr = document.createElement("tr");
    tr.append(cell(m.name));
    tr.append(cell(m.device_id, "mono"));
    const shown = m.enabled && !m.suspended;
    tr.append(switchCell(shown, `${m.name} enabled`,
      m.suspended ? "Off: suspended by your provider. Only they can switch it back on."
        : !m.owned ? `${m.enabled ? "On" : "Off"}: shared with you, so its owner decides.`
          : m.enabled ? "On: your operators and viewers see this machine. Switch off to hide it; it keeps recording."
            : "Off: hidden from your operators and viewers. Switch on to show it again.",
      m.owned && !m.suspended ? (next) => setMachineEnabled(m, next) : null,
      m.suspended ? "Suspended by provider" : ""));
    tr.append(cell(m.last_seen ? fmtDate(m.last_seen) : "Waiting for first connection"));
    const actions = document.createElement("td");
    if (!m.owned) {
      actions.textContent = "Shared with you";
      actions.className = "hint";
    }
    tr.append(actions);
    tbody.append(tr);
  }
}

async function setMachineEnabled(machine, enabled) {
  if (!enabled && !confirm(`Disable ${machine.name}?\n\nYour viewers and operators no longer see it. It keeps recording.`)) return;
  try {
    await api(`/machines/${encodeURIComponent(machine.device_id)}`, {
      method: "PATCH", body: JSON.stringify({ enabled }),
    });
    banner(`${machine.name} ${enabled ? "enabled" : "disabled"}.`);
    await load();
  } catch (err) { banner(err.message, true); }
}

// --------------------------------------------------------------- bootstrap
const seatsFull = () => (org.active_users ?? 0) >= (org.max_users ?? 10);
const seatsOver = () => Math.max(0, (org.active_users ?? 0) - (org.max_users ?? 10));
const countUsers = (n, kind = "") => `${n} ${kind}user${n === 1 ? "" : "s"}`;
function limitMessage() {
  const over = seatsOver();
  const state = over ? `has ${countUsers(org.active_users, "active ")}, over its limit of ${org.max_users}`
    : `has reached its limit of ${countUsers(org.max_users)}`;
  // With a limit of 1 the only seat is this admin's own: nothing to disable.
  const free = org.max_users === 1 ? "" : `, or disable ${over ? countUsers(over + 1) : "a user"} first`;
  return `Your organisation ${state}. Contact ${org.provider} to raise it${free}.`;
}

function renderSeats() {
  const node = $("seatCount");
  node.textContent = `${org.active_users ?? 0} / ${org.max_users ?? 10} users`
    + (seatsOver() ? ` — ${seatsOver()} over the limit` : seatsFull() ? " — limit reached" : "");
  node.dataset.tip = "Active users compared with the maximum allowed. Your own account is counted; disabled users are not.";
  node.classList.toggle("is-full", seatsFull());
}

async function load() {
  [users, machines, org] = await Promise.all([api("/users"), api("/machines"), api("")]);
  renderSeats();
  renderUsers();
  renderMachines();
}

for (const tab of document.querySelectorAll(".tab")) {
  tab.addEventListener("click", () => {
    for (const other of document.querySelectorAll(".tab")) other.classList.toggle("is-active", other === tab);
    for (const panel of document.querySelectorAll(".panel")) panel.hidden = panel.id !== `tab-${tab.dataset.tab}`;
  });
}

api("").then((org) => { if (org.name) { $("orgName").textContent = org.name; document.title = `UFAMeasy — ${org.name}`; } })
  .catch(() => {});
fetch("/api/me", { credentials: "same-origin" })
  .then((r) => (r.ok ? r.json() : null))
  .then((me) => { if (me) $("who").textContent = me.display_name || me.username; })
  .catch(() => {});
load().catch((err) => banner(`Could not load your organisation: ${err.message}`, true));

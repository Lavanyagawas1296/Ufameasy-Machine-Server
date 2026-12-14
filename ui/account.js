"use strict";

const $ = (id) => document.getElementById(id);

function banner(message, isError = false) {
  const node = $("banner");
  node.textContent = message;
  node.classList.toggle("is-error", isError);
  node.hidden = false;
}

$("pwForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  const f = event.target.elements;
  if (f.next.value !== f.again.value) { banner("The two new passwords do not match.", true); return; }
  try {
    const res = await fetch("/api/me/password", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ current_password: f.current.value, new_password: f.next.value }),
    });
    if (res.status === 401) { location.href = "/login"; return; }
    if (!res.ok) {
      const body = await res.json().catch(() => null);
      const detail = body && body.detail;
      throw new Error(Array.isArray(detail) ? detail.map((d) => d.msg).join("; ") : (detail || `HTTP ${res.status}`));
    }
    event.target.reset();
    banner("Password changed.");
  } catch (err) { banner(err.message, true); }
});

fetch("/api/me", { credentials: "same-origin" })
  .then((r) => (r.ok ? r.json() : null))
  .then((me) => {
    if (!me) return;
    $("who").textContent = me.display_name || me.username;
    const perms = me.permissions || [];
    // Back to wherever this user normally works.
    if (perms.includes("manage_users")) $("backLink").href = "/admin";
    else if (perms.includes("manage_company_machines")) $("backLink").href = "/org";
  })
  .catch(() => {});

"use strict";

const $ = (id) => document.getElementById(id);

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

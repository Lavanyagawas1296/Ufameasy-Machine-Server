"use strict";
const passwordInput = document.getElementById("password");
const reveal = document.getElementById("reveal");
if (reveal) {
  reveal.addEventListener("click", () => {
    const shown = passwordInput.type === "text";
    passwordInput.type = shown ? "password" : "text";
    reveal.textContent = shown ? "Show" : "Hide";
    reveal.setAttribute("aria-pressed", String(!shown));
    passwordInput.focus();
  });
}

document.getElementById("loginForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const error = document.getElementById("error");
  error.textContent = "";
  let response;
  try {
    response = await fetch("login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      // Trailing spaces are invisible in the field but change the username.
      body: JSON.stringify({ username: form.username.value.trim(), password: form.password.value }),
    });
  } catch {
    error.textContent = "Cannot reach the server. Check your connection and try again.";
    return;
  }
  if (response.ok) {
    // Administrators land on the console, everyone else on the dashboard.
    const body = await response.json().catch(() => ({}));
    location.replace(body.redirect || "/");
    return;
  }
  if (response.status === 429) {
    // Too many attempts: say so, or the correct password looks wrong too.
    const seconds = Number(response.headers.get("Retry-After") || 0);
    const minutes = Math.ceil(seconds / 60);
    error.textContent = seconds
      ? `Too many failed attempts. Try again in about ${minutes} minute${minutes === 1 ? "" : "s"}.`
      : "Too many failed attempts. Try again shortly.";
    return;
  }
  if (response.status >= 500) {
    error.textContent = "The server had a problem signing you in. Try again in a moment.";
    return;
  }
  error.textContent = "Invalid username or password.";
});

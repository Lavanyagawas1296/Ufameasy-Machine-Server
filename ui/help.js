"use strict";

// Help tooltips: any element with data-tip="text" shows it on mouse over or
// keyboard focus, and a heading or label also on tap. One bubble for the page,
// placed in the browser window, so tables and cards cannot cut it off.
(() => {
  const bubble = document.createElement("div");
  bubble.id = "helpTip";
  bubble.setAttribute("role", "tooltip");
  bubble.hidden = true;
  // A popover is drawn above open dialogs too; older browsers use z-index.
  if ("popover" in bubble) bubble.popover = "manual";
  document.body.append(bubble);

  const CONTROLS = "button, a, select, input, textarea";
  let current = null;
  let timer = null;

  function hide() {
    clearTimeout(timer);
    if (current) current.removeAttribute("aria-describedby");
    current = null;
    if (bubble.hidden) return;
    if (bubble.popover) bubble.hidePopover();
    bubble.hidden = true;
  }

  function show(target) {
    if (!target.isConnected) return;
    hide();
    current = target;
    bubble.textContent = target.dataset.tip;
    bubble.hidden = false;
    if (bubble.popover) bubble.showPopover();
    target.setAttribute("aria-describedby", "helpTip");
    place();
  }

  // A heading can be much wider than its text: point at the text itself.
  function rectOf(target) {
    if (target.matches(CONTROLS)) return target.getBoundingClientRect();
    const range = document.createRange();
    range.selectNodeContents(target);
    return range.getBoundingClientRect();
  }

  function place() {
    const at = rectOf(current);
    const box = bubble.getBoundingClientRect();
    const left = Math.max(12, Math.min(at.left + at.width / 2 - box.width / 2, innerWidth - box.width - 12));
    const below = at.bottom + 8;
    bubble.style.left = `${left}px`;
    bubble.style.top = `${below + box.height > innerHeight - 8 ? Math.max(8, at.top - box.height - 8) : below}px`;
  }

  const targetOf = (event) => (event.target instanceof Element ? event.target.closest("[data-tip]") : null);

  // The page moving under a resting mouse also fires mouseover; only a real
  // movement may replace a tooltip opened from the keyboard.
  let mouseAt = "";
  document.addEventListener("mousemove", (event) => { mouseAt = `${event.screenX},${event.screenY}`; }, { passive: true });

  document.addEventListener("mouseover", (event) => {
    if (`${event.screenX},${event.screenY}` === mouseAt) return;
    const target = targetOf(event);
    if (target === current) return;
    hide();
    // Wait a moment, so the bubble does not flash while the mouse passes.
    if (target) timer = setTimeout(show, 300, target);
  });
  document.documentElement.addEventListener("mouseleave", hide);
  document.addEventListener("focusin", (event) => {
    const target = targetOf(event);
    if (target && target.matches(":focus-visible")) show(target);
  });
  document.addEventListener("focusout", hide);
  document.addEventListener("click", (event) => {
    const target = targetOf(event);
    if (target && !target.matches(CONTROLS)) show(target);
    else hide();
  });
  document.addEventListener("keydown", (event) => { if (event.key === "Escape") hide(); });
  // Follow the page: focusing an icon can itself scroll it into view.
  document.addEventListener("scroll", () => {
    if (!current) return;
    const at = current.getBoundingClientRect();
    if (at.bottom < 0 || at.top > innerHeight) hide();
    else place();
  }, true);

  // Headings and labels are not normally reachable with the Tab key.
  for (const label of document.querySelectorAll("[data-tip]")) {
    if (!label.matches(CONTROLS)) label.tabIndex = 0;
  }
})();

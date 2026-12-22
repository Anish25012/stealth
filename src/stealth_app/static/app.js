// The dashboard's only behaviour script. Every page works without it: it adds copy-to-clipboard,
// sheets (<dialog>), toasts, and the appearance controls.

// Copy an error report. Without this, the details are still in a selectable text box.
document.querySelectorAll("[data-copy]").forEach((button) => {
  button.addEventListener("click", async () => {
    const box = document.getElementById(button.dataset.copy);
    try {
      await navigator.clipboard.writeText(box.value);
    } catch {
      box.select();
      document.execCommand("copy");
    }
    const done = document.querySelector("[data-copied]");
    if (done) done.hidden = false;
    toast(button.dataset.copyText || "Copied. Paste it into a message to whoever is helping you.");
  });
});

// Print buttons (the recovery code). The page's print styles show only what matters.
document.querySelectorAll("[data-print]").forEach((button) => {
  button.addEventListener("click", () => window.print());
});

// Sheets: a button with data-open="id" opens <dialog id="id">. Buttons inside with
// value="cancel" in a method="dialog" form close it, with no script needed.
document.querySelectorAll("[data-open]").forEach((button) => {
  button.addEventListener("click", () => {
    const dialog = document.getElementById(button.dataset.open);
    if (dialog && dialog.showModal) dialog.showModal();
  });
});
document.querySelectorAll("dialog.sheet").forEach((dialog) => {
  // A click on the dimmed area outside the sheet closes it, as on macOS and iOS.
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();
  });
});

// Toasts: brief, polite status messages. They never carry the only copy of important news.
function toast(text, tone = "good") {
  let stack = document.querySelector(".toasts:not(.static)");
  if (!stack) {
    stack = document.createElement("div");
    stack.className = "toasts";
    stack.setAttribute("role", "status");
    stack.setAttribute("aria-live", "polite");
    document.body.append(stack);
  }
  const icons = { good: "circle-check", waiting: "info", action: "triangle-alert", problem: "circle-alert" };
  const item = document.createElement("div");
  item.className = "toast";
  item.innerHTML =
    `<span class="glyph tone-${tone}"><svg class="icon" aria-hidden="true"><use href="/static/icons.svg#${icons[tone] || "info"}"></use></svg></span>` +
    `<p></p><button class="button plain small icon-only" type="button" aria-label="Dismiss">` +
    `<svg class="icon s" aria-hidden="true"><use href="/static/icons.svg#x"></use></svg></button>`;
  item.querySelector("p").textContent = text;
  const dismiss = () => {
    item.classList.add("leaving");
    item.addEventListener("animationend", () => item.remove(), { once: true });
  };
  item.querySelector("button").addEventListener("click", dismiss);
  stack.append(item);
  setTimeout(dismiss, 6000);
}
document.querySelectorAll("[data-toast]").forEach((button) => {
  button.addEventListener("click", () => toast(button.dataset.toast, button.dataset.tone));
});

// Appearance. The server keeps the choice and writes it into every page; this only saves the
// trip: it tells the server, then changes the colours in place.
(() => {
  const apply = (theme, csrf) => {
    const root = document.documentElement;
    if (theme === "system") delete root.dataset.theme;
    else root.dataset.theme = theme;
    document.querySelectorAll(".theme-switch button").forEach((button) => {
      button.setAttribute("aria-pressed", String(button.value === theme));
    });
    document.querySelectorAll('.theme-choice input[name="theme"]').forEach((input) => {
      input.checked = input.value === theme;
    });
    fetch("/settings/theme", {
      method: "POST",
      headers: { "X-Requested-With": "stealth" },
      body: new URLSearchParams({ csrf, theme }),
    });
  };
  document.querySelectorAll(".theme-switch").forEach((form) => {
    form.addEventListener("submit", (event) => {
      if (!event.submitter?.value) return;
      event.preventDefault();
      apply(event.submitter.value, form.querySelector('input[name="csrf"]').value);
    });
  });
  document.querySelectorAll(".theme-choice").forEach((form) => {
    form.addEventListener("change", (event) => {
      apply(event.target.value, form.querySelector('input[name="csrf"]').value);
    });
  });
})();

// Numbers count up to their value as the page arrives: the ring's figure and the stat cards.
// The final number is already in the page, so without this (or with reduced motion) it just shows.
(() => {
  if (matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  if (document.body.classList.contains("refreshing")) return;
  const ease = (t) => 1 - Math.pow(1 - t, 4);
  document.querySelectorAll(".ring-number, .stat-number, .strip-number").forEach((el, i) => {
    const match = el.textContent.trim().match(/^(\d+)(.*)$/);
    if (!match) return;
    const target = Number(match[1]);
    const suffix = match[2];
    if (target === 0) return;
    const duration = el.classList.contains("ring-number") ? 1100 : 700;
    const delay = el.classList.contains("ring-number") ? 150 : 120 + i * 50;
    el.textContent = `0${suffix}`;
    let start;
    const step = (now) => {
      start ??= now + delay;
      const t = Math.min(Math.max((now - start) / duration, 0), 1);
      el.textContent = `${Math.round(ease(t) * target)}${suffix}`;
      if (t < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  });
})();

// "Stealth X is available. Install now?" The check runs as Stealth starts, so the first page can
// load before the answer's in: ask again for a while. Settings has the same choice as a plain button.
(() => {
  if (!("askForUpdate" in document.documentElement.dataset)) return;
  const busy = document.body.classList.contains("refreshing");
  if (busy || location.pathname.startsWith("/setup") || !window.HTMLDialogElement) return;
  let tries = 40;
  const ask = async () => {
    const response = await fetch("/updates/offer").catch(() => null);
    if (response?.status === 202 && --tries > 0) setTimeout(ask, 4000);
    if (response?.status !== 200) return;
    const holder = document.createElement("div");
    holder.innerHTML = await response.text();
    const sheet = holder.querySelector("dialog");
    // Never on top of another sheet: the next page will offer it.
    if (!sheet || document.querySelector("dialog[open]")) return;
    document.body.append(sheet);
    // "Not now", Escape and a click outside all close it, and all mean not until the next launch.
    sheet.addEventListener("close", () => {
      const csrf = sheet.querySelector('input[name="csrf"]').value;
      fetch("/updates/later", { method: "POST", body: new URLSearchParams({ csrf }) });
      sheet.remove();
    });
    sheet.addEventListener("click", (event) => {
      if (event.target === sheet) sheet.close();
    });
    sheet.showModal();
  };
  ask();
})();

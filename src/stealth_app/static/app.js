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
// trip: it tells the server, then changes the colours in place. The whole window changes as one
// picture (a view transition) with every other transition paused, so nothing lags behind.
(() => {
  const root = document.documentElement;
  const still = matchMedia("(prefers-reduced-motion: reduce)");
  let running = null; // the change on screen now, if any
  let saving = Promise.resolve(); // saves go to the server one at a time, in the order chosen
  const show = (theme) => {
    if (theme === "system") delete root.dataset.theme;
    else root.dataset.theme = theme;
    document.querySelectorAll(".theme-switch button").forEach((button) => {
      button.setAttribute("aria-pressed", String(button.value === theme));
    });
    document.querySelectorAll('.theme-choice input[name="theme"]').forEach((input) => {
      input.checked = input.value === theme;
    });
  };
  const apply = (theme, csrf) => {
    saving = saving
      .then(() =>
        fetch("/settings/theme", {
          method: "POST",
          headers: { "X-Requested-With": "stealth" },
          body: new URLSearchParams({ csrf, theme }),
        }),
      )
      .catch(() => {});
    // A second click while the first is still fading: finish that one at once, then start again.
    if (running) running.skipTransition();
    root.classList.add("theme-changing");
    const done = (mine) => {
      if (running === mine) {
        running = null;
        root.classList.remove("theme-changing");
      }
    };
    if (!document.startViewTransition || still.matches) {
      show(theme);
      const mine = (running = { skipTransition() {} });
      requestAnimationFrame(() => requestAnimationFrame(() => done(mine)));
      return;
    }
    const mine = (running = document.startViewTransition(() => show(theme)));
    mine.finished.then(() => done(mine), () => done(mine));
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

// Numbers count to their value only when that says something: from nought as Stealth opens, and
// from the old figure when one has changed since this page was last seen. Otherwise they're just
// there. The final number is always in the page already.
const count = (() => {
  const still = matchMedia("(prefers-reduced-motion: reduce)");
  const ease = (t) => 1 - Math.pow(1 - t, 3);
  const key = (i) => `stealth-n:${location.pathname}:${i}`;
  const read = (i) => {
    try {
      const was = sessionStorage.getItem(key(i));
      return was === null ? null : Number(was);
    } catch {
      return null;
    }
  };
  const write = (i, value) => {
    try {
      sessionStorage.setItem(key(i), String(value));
    } catch {
      // no storage: the numbers simply never count
    }
  };
  const run = (el, from, target, suffix) => {
    const token = (el.counting = {});
    let start;
    const step = (now) => {
      if (el.counting !== token) return; // a newer figure took over
      start ??= now;
      const t = Math.min((now - start) / 400, 1);
      el.firstChild.nodeValue = `${Math.round(from + ease(t) * (target - from))}${suffix}`;
      if (t < 1) requestAnimationFrame(step);
      else delete el.counting;
    };
    requestAnimationFrame(step);
  };
  return (arriving) => {
    document.querySelectorAll(".ring-number, .stat-number, .strip-number").forEach((el, i) => {
      const text = el.firstChild;
      if (!text || text.nodeType !== Node.TEXT_NODE) return;
      const match = text.nodeValue.trim().match(/^(\d+)(\D.*)?$/);
      if (!match) return;
      const target = Number(match[1]);
      const suffix = match[2] || "";
      const was = read(i);
      write(i, target);
      const from = arriving ? 0 : was;
      if (from === null || from === target || still.matches) return;
      text.nodeValue = `${from}${suffix}`;
      run(el, from, target, suffix);
    });
  };
})();
count(document.documentElement.classList.contains("arriving"));

// Pages that follow work in progress (a running check, a job, waiting for Google). Every few
// seconds the page is fetched again and only what differs is changed, in place: where you've
// scrolled to, what has focus and which sections are open all stay as they are.
(() => {
  const every = Number(document.querySelector('meta[name="stealth-live"]')?.content);
  if (!every) return;
  const KEEP = new Set(["open"]); // the reader's own doing, not the server's
  const same = (a, b) => a.nodeType === b.nodeType && a.nodeName === b.nodeName && a.id === b.id;
  const attributes = (old, fresh) => {
    for (const { name } of [...old.attributes]) {
      if (!fresh.hasAttribute(name) && !KEEP.has(name)) old.removeAttribute(name);
    }
    for (const { name, value } of [...fresh.attributes]) {
      if (KEEP.has(name) && old.localName === "details") continue;
      if (name === "value" && old === document.activeElement) continue;
      if (old.getAttribute(name) !== value) old.setAttribute(name, value);
    }
  };
  const morph = (old, fresh) => {
    if (old.isEqualNode(fresh)) return;
    if (old.nodeType !== Node.ELEMENT_NODE) {
      if (old.nodeValue !== fresh.nodeValue) old.nodeValue = fresh.nodeValue;
      return;
    }
    attributes(old, fresh);
    const before = [...old.childNodes];
    const after = [...fresh.childNodes];
    for (let i = 0; i < after.length; i++) {
      const mine = before[i];
      if (mine && same(mine, after[i])) {
        morph(mine, after[i]);
      } else {
        const added = document.importNode(after[i], true);
        if (added.nodeType === Node.ELEMENT_NODE && old.matches(".timeline, .rows, .tasks")) {
          added.classList.add("fresh");
        }
        if (mine) mine.replaceWith(added);
        else old.append(added);
      }
    }
    for (const extra of before.slice(after.length)) extra.remove();
  };
  let stopped = false;
  const tick = async () => {
    if (stopped) return;
    if (document.hidden) return void setTimeout(tick, every * 1000);
    let response;
    try {
      response = await fetch(location.href, { headers: { "X-Requested-With": "stealth" } });
    } catch {
      return void setTimeout(tick, every * 1000); // Stealth is busy or restarting: ask again
    }
    const there = new URL(response.url);
    if (response.redirected && there.pathname !== location.pathname) {
      location.replace(response.url); // the work is over and the page has moved on
      return;
    }
    if (!response.ok) return void setTimeout(tick, every * 1000);
    const fresh = new DOMParser().parseFromString(await response.text(), "text/html");
    for (const part of ["main", ".sidebar .nav"]) {
      const old = document.querySelector(part);
      const next = fresh.querySelector(part);
      if (old && next) morph(old, next);
    }
    document.title = fresh.title;
    document.body.className = fresh.body.className;
    count(false);
    if (fresh.querySelector('meta[name="stealth-live"]')) setTimeout(tick, every * 1000);
    else stopped = true; // finished: the page now says so, and stays put
  };
  setTimeout(tick, every * 1000);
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

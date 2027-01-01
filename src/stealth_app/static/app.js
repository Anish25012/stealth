// The dashboard's only behaviour script. Every page works without it: it adds copy-to-clipboard,
// sheets (<dialog>), toasts, the appearance controls, and going from page to page in place.
//
// It is loaded once and stays while pages come and go ("Going from page to page", below). So
// presses are listened for on the document, not on each button; `begin` does what a page needs
// as it is put on screen; and what belongs to one page alone stops at the "stealth-leave" event.

// The icon sheet, by the same version as this script, so the window's kept copy is used.
const ICONS = "/static/icons.svg" + new URL(document.currentScript.src).search;

const modified = (event) => event.metaKey || event.ctrlKey || event.shiftKey || event.altKey;
const still = matchMedia("(prefers-reduced-motion: reduce)");

document.addEventListener("click", (event) => {
  const on = (selector) => event.target.closest?.(selector);
  let button;
  // "Go back and try again" on an error page: back to the form, with what was typed still there.
  if (on("[data-back]")) history.back();
  else if ((button = on("[data-copy]"))) copyText(button);
  else if (on("[data-print]")) window.print(); // the page's print styles show only what matters
  else if ((button = on("[data-open]"))) openSheet(button.dataset.open);
  else if ((button = on("dialog [data-close]"))) button.closest("dialog").close();
  else if ((button = on("[data-toast]"))) toast(button.dataset.toast, button.dataset.tone);
  else if (event.target.matches?.("dialog.sheet")) {
    // A click on the dimmed area outside the sheet closes it, as on macOS and iOS.
    // (Not the second half of a double-click on the button that opened it.)
    if (performance.now() - Number(event.target.dataset.opened) < 500) return;
    event.target.close();
  }
});

// What Stealth is doing. A daily check can take many minutes, so every page says when one is
// running (the note in the toolbar), and a form that has to wait its turn waits here, on the same
// page, with what was typed left alone. `data-anytime` forms never wait; `data-alone` ones can't
// go in a gap between two emails, only when the work is over (but their `data-gap` button can).
const askStatus = async (query = "") => {
  try {
    const answer = await fetch(`/status${query}`, { signal: AbortSignal.timeout(5000) });
    if (!answer.ok) return null;
    const now = await answer.json();
    showWork(now.doing);
    return now;
  } catch {
    return null; // no answer: whoever asked carries on as if nothing were running
  }
};
const showWork = (doing) => {
  const note = document.querySelector("[data-at-work]");
  if (!note || note.textContent.trim() === (doing || "")) return;
  if (!doing) return void note.replaceChildren();
  const spinner = Object.assign(document.createElement("span"), { className: "spinner" });
  spinner.setAttribute("aria-hidden", "true");
  const words = Object.assign(document.createElement("span"), { textContent: doing });
  note.replaceChildren(spinner, words);
};
// Asks every so often. One timer for the life of the window: a new page says what is going on
// itself, so it only starts the wait again.
const lookAgain = (() => {
  const note = document.querySelector("[data-at-work]");
  if (!note) return () => {};
  let timer = null;
  const again = () => {
    clearTimeout(timer);
    timer = setTimeout(look, note.textContent.trim() ? 2000 : 10000);
  };
  const look = async () => {
    if (document.hidden) return void (timer = null); // picked up again when it's looked at
    await askStatus();
    again();
  };
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && timer === null) timer = setTimeout(look, 0);
  });
  again();
  return again;
})();

const turnTaken = new WeakSet(); // forms whose turn has come: the next submit goes through
let turnWait = null; // the one form waiting on this page, its button, and how to call it off
const CALLED_OFF = "Nothing was changed.";
let cameBack = -Infinity; // when the person came back to this window, if they had left it
let uncovered = -Infinity; // when the last sheet closed
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) cameBack = performance.now();
});
// ("close" doesn't bubble, so it is caught on its way down.)
document.addEventListener(
  "close",
  () => {
    uncovered = performance.now();
    turnWait?.place(); // back beside its button, in view again
  },
  true,
);
const pauseFor = (ms) => new Promise((done) => setTimeout(done, ms));
// What can't be undone (a letter sent, a person deleted) goes only while the person can see it
// waiting. The same list as FINAL in dashboard.py, and a test keeps them the same.
const FINAL = [
  "/approve",
  "/cycle",
  "/people/delete",
  "/setup/restore",
  "/updates/install",
  "/details/remove",
  "/details/follow-up",
  "/details/follow-up/again",
  "/companies/add",
  "/companies/add/[^/]+",
  "/companies/add/[^/]+/forget",
  "/cases/[^/]+/complain",
  "/cases/[^/]+/respond",
  "/cases/[^/]+/skip",
  "/cases/[^/]+/outcome",
  "/cases/[^/]+/form-done",
  "/cases/[^/]+/unsure",
  "/forms/[^/]+/send",
  "/forms/[^/]+/sent",
  "/forms/[^/]+/robot",
  "/forms/[^/]+/went",
  "/forms/[^/]+/not-gone",
  "/old-accounts/[^/]+/delete",
  "/recovery/[^/]+/delete",
  "/recovery/[^/]+/log/[^/]+/delete",
  "/protect/cifas/forget",
  "/protect/breaches/key/forget",
];
const finalPaths = new RegExp(`^(?:${FINAL.join("|")})$`);
const isFinal = (form) => finalPaths.test((form.getAttribute("action") || "").split("?")[0]);
const wordsOf = (button) => button?.textContent.trim().replace(/\s+/g, " ") || "";
function ourTurn(form, button) {
  if (form.dataset.sent) return true; // a second press, dropped below
  if (turnTaken.delete(form)) return true;
  // Switching Autopilot off, whatever waits. What was typed elsewhere on the page is still kept.
  if (form.dataset.anytime === "always") return keepTyped(form), true;
  if (turnWait && turnWait.form !== form) {
    // One wait on a page: the first to go would leave the page, and lose the other.
    toast("One thing at a time: Stealth is still saving your last change.", "waiting");
    return false;
  }
  if (turnWait && turnWait.button === button) return false; // the same press again
  turnWait?.stop(); // another button on the same form: that is what the person wants now
  if ("anytime" in form.dataset && !("waits" in (button?.dataset || {})))
    return keepTyped(form), true;
  waitForTurn(form, button);
  return false;
}
async function waitForTurn(form, button) {
  const alone = "alone" in form.dataset && !("gap" in (button?.dataset || {}));
  const final = isFinal(form);
  const page = "busy" in form.dataset && !final; // the page that is only for waiting
  // The sheet this was pressed in: closing it, by any route, calls the wait off.
  const sheet = form.closest("dialog") || button?.closest("dialog");
  // Any other sheet covers the page, and asks something first. The note and its Cancel go into
  // that sheet, and the form holds until the person has closed it and seen the page again.
  const cover = () => [...document.querySelectorAll("dialog[open]")].findLast((d) => d !== sheet);
  const wait = { form, button, over: false };
  wait.place = () => {
    if (!wait.note || page) return;
    const over = cover();
    if (over ? over.contains(wait.note) : wait.at === form && wait.note.isConnected) return;
    wait.note.classList.toggle("own", !over); // one Cancel at a time in its own sheet (app.css)
    if (over) (over.querySelector(".sheet-body, form") || over).append(wait.note);
    else placeNote(form, button, wait.note);
    wait.at = over || form;
  };
  turnWait = wait;
  // `said` is false when there's nothing to say: its turn has come, or another button took over.
  const stop = (said = false) => {
    if (wait.over) return;
    wait.over = true;
    if (turnWait === wait) turnWait = null;
    removeEventListener("pagehide", leave);
    removeEventListener("stealth-leave", leave);
    sheet?.removeEventListener("close", calledOff);
    if (said && wait.note) sayCalledOff(wait.note);
    else if (said) toast(CALLED_OFF, "waiting"); // called off before there was time for a note
    else wait.note?.remove();
  };
  const calledOff = () => stop(true);
  const leave = () => {
    if (wait.note || page) remember("stealth-called-off", "1"); // the next page says so
    stop();
  };
  wait.stop = stop;
  addEventListener("pagehide", leave);
  addEventListener("stealth-leave", leave); // the same, when the next page is put in place
  sheet?.addEventListener("close", calledOff);
  let now = await askStatus(alone ? "?alone=1" : "");
  // In view again: long enough to see that it is waiting, and to press Cancel.
  const justNow = (when) => performance.now() - when < 3000;
  const outOfSight = () =>
    cover() || justNow(uncovered) || (final && (document.hidden || justNow(cameBack)));
  const holds = () => now?.busy || cover() || (wait.note && (outOfSight() || (final && !now)));
  while (!wait.over && holds()) {
    if (page) {
      const line = document.querySelector("[data-busy-now]");
      if (now && line.textContent !== now.say) line.textContent = now.say;
    } else {
      wait.note ??= waitingNote(button, calledOff);
      const saves = /^(save|add|change)\b/i.test(wordsOf(button));
      const what = wordsOf(button) ? `\u201c${wordsOf(button)}\u201d` : "This";
      const will = saves && !final ? "Your change will be saved" : `${what} will go ahead`;
      let text;
      if (!now) text = `Stealth isn't answering just now. ${will} once it does. Keep this page open.`;
      else if (now.busy)
        text = `${now.say} ${will} as soon as ${alone ? "that's done" : "there's a gap"}. Keep this page open.`;
      else if (cover()) text = `${will} after you close this.`;
      else text = /\bsend\b/i.test(what) ? "Sending in a moment\u2026" : `${will} in a moment.`;
      wait.place(); // (A page that updates itself drops the note.)
      const line = wait.note.querySelector("p");
      if (line.textContent !== text) line.textContent = text;
    }
    await pauseFor(1000);
    if (!form.isConnected) calledOff();
    if (!wait.over) now = await askStatus(alone ? "?alone=1" : "?want=1");
  }
  if (wait.over) return;
  if (!form.isConnected || (sheet && !sheet.open)) return calledOff();
  stop();
  keepTyped(form);
  turnTaken.add(form);
  form.requestSubmit(button?.isConnected && button.form === form ? button : null);
  turnTaken.delete(form); // still there if the browser found a field to put right
}
// What was typed, ticked or chosen in another form while one waited: the page is about to go, so it
// is put back when this page next opens. Never a password, a code or an "I'm sure" tick, or what a
// sheet asked for. Nor the Autopilot switch or what a company's reply said: put back later, each
// would show something about Stealth or a request that is no longer so.
const boxes = "input:not([type=hidden], [type=password], [type=file]), textarea, select";
const ticks = (box) => box.type === "radio" || box.type === "checkbox";
const changed = (box) => {
  if (ticks(box)) return box.checked !== box.defaultChecked;
  if (box.localName !== "select") return box.value !== box.defaultValue;
  const was = [...box.options].find((option) => option.defaultSelected) ?? box.options[0];
  return box.value !== was?.value;
};
// It is kept with whose page it was (`data-whose`), and thrown away on a page of anyone else's.
const TYPED = "stealth-typed";
const whoseIs = (doc) => doc.querySelector("main")?.dataset.whose;
const whose = () => whoseIs(document);
// Another window may have switched to someone else. Then nothing of the page on screen, or of
// those kept to go back to, may stay: the browser loads the next one whole, which drops them all.
const sameWhose = (fresh) => whoseIs(fresh) === whose();
const nameOf = (box) => {
  const hidden = [...box.form.querySelectorAll("input[type=hidden]:not([name=csrf])")];
  const about = hidden.map((field) => `${field.name}=${field.value}`);
  const which = ticks(box) ? [box.value] : []; // several can share a name
  return [box.form.getAttribute("action"), ...about, box.name, ...which].join(" ");
};
// What was typed on each page, by its address, for one person at a time.
function typedBefore() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(TYPED));
    return saved?.whose === whose() ? saved.kept : {};
  } catch {
    return {}; // no storage: nothing was kept
  }
}
function rememberTyped(kept) {
  if (Object.keys(kept).length) return remember(TYPED, JSON.stringify({ whose: whose(), kept }));
  try {
    sessionStorage.removeItem(TYPED);
  } catch {
    // no storage: there is nothing to forget
  }
}
function keepTyped(going) {
  const typed = [...document.querySelectorAll(`main form :is(${boxes})`)].filter(
    (box) =>
      box.form && box.form !== going && changed(box) && !box.closest("dialog") &&
      !box.matches(HOLD_BOXES) && // Stealth has these itself (`showHeld`)
      !/passw|secret|token|code|key|pin|confirm|^autopilot$|^outcome$/i.test(box.name),
  );
  if (typed.length === 0 || !whose()) return;
  const kept = typed.map((box) => [nameOf(box), ticks(box) ? box.checked : box.value]);
  rememberTyped({ ...typedBefore(), [location.pathname]: kept });
}
function putBackTyped() {
  if (!whose()) return; // a page about nobody: what was kept waits
  const { [location.pathname]: here, ...others } = typedBefore();
  rememberTyped(others); // and nothing of anyone else's
  if (!here) return;
  for (const box of document.querySelectorAll(`main form :is(${boxes})`)) {
    const found = here.find(([name]) => name === nameOf(box));
    if (!found) continue;
    box[ticks(box) ? "checked" : "value"] = found[1];
    const folded = box.closest("details");
    if (folded) folded.open = true;
  }
}
// What was changed in a form and not saved yet is said beside its Save button, so that a tick
// nobody saved never looks done.
function sayUnsaved(form) {
  const line = form?.querySelector(".unsaved");
  if (!line) return;
  const fields = [...form.querySelectorAll(boxes)].some(changed);
  if (fields === !!line.firstChild) return;
  line.replaceChildren();
  if (!fields) return;
  const badge = document.createElement("span");
  badge.className = "badge tone-action";
  badge.textContent = "Not saved yet";
  line.append(badge);
}
const sayAllUnsaved = () => document.querySelectorAll("form[data-says-unsaved]").forEach(sayUnsaved);
document.addEventListener("input", (event) => sayUnsaved(event.target.closest?.("form[data-says-unsaved]")));
function waitingNote(button, calledOff) {
  const note = document.createElement("div");
  note.className = "waiting-turn";
  note.innerHTML =
    `<span class="spinner" aria-hidden="true"></span><p role="status"></p>` +
    `<button class="button secondary small" type="button"></button>`;
  const cancel = note.querySelector("button");
  cancel.textContent = /^save\b/i.test(wordsOf(button)) ? "Don't save" : "Cancel";
  cancel.addEventListener("click", () => {
    calledOff();
    button?.focus();
  });
  return note;
}
function sayCalledOff(note) {
  if (!note.isConnected || note.closest("dialog:not([open])") || !note.getClientRects().length) {
    note.remove(); // it was in a sheet that has closed
    return toast(CALLED_OFF, "waiting");
  }
  // In the same line that said it was waiting: a screen reader is listening to it already.
  note.className = "called-off";
  note.querySelectorAll(".spinner, button").forEach((part) => part.remove());
  note.querySelector("p").textContent = CALLED_OFF;
  setTimeout(() => note.remove(), 6000);
}
function remember(key, value) {
  try {
    sessionStorage.setItem(key, value);
  } catch {
    // no storage: nothing is said, and still nothing was changed
  }
}
function placeNote(form, button, note) {
  // Right under the button pressed, or under the form if its buttons have no row of their own.
  document.querySelectorAll(".called-off").forEach((old) => old.remove());
  const row = button?.closest(".button-row");
  const under = row && row !== form && form.contains(row) ? row : form;
  // A button at the end of a line in a list: the note is the line's last part, on a line of
  // its own (app.css). Beside the button, it took the line's room and squeezed its words to
  // one a line.
  const line = under.closest(".row:not(a)");
  if (line) line.append(note);
  else under.after(note);
}
// The page for a form that was sent but had to wait: it goes again by itself when it can. Not
// for ever, though, if it keeps coming back here: then it's up to "Try again". And never by
// itself for what can't be undone: the page says when it can go, and the person presses.
(() => {
  const form = document.querySelector("form[data-busy]");
  if (!form) return;
  if (isFinal(form)) {
    const line = document.querySelector("[data-busy-now]");
    const look = async () => {
      const now = turnWait ? null : await askStatus("alone" in form.dataset ? "?alone=1" : "");
      const text = now?.busy ? now.say : "Stealth is ready when you are.";
      if (now && !turnWait && line.textContent !== text) line.textContent = text;
      setTimeout(look, 2000);
    };
    return void setTimeout(look, 1000);
  }
  const key = `stealth-again:${form.getAttribute("action")}`;
  let tries = 0;
  try {
    const [count, at] = (sessionStorage.getItem(key) || "0 0").split(" ").map(Number);
    tries = Date.now() - at < 60000 ? count : 0;
    sessionStorage.setItem(key, `${tries + 1} ${Date.now()}`);
  } catch {
    return; // nothing to count with
  }
  if (tries < 5) setTimeout(() => ourTurn(form, null), 1500);
})();

// One press is one action. A second press of the same button while the first is still on its
// way (a double-click, an impatient Enter) is dropped, so nothing is done or sent twice and no
// "that didn't work" page turns up for something that did. `data-done` says what to confirm on
// the page that follows.
document.addEventListener("submit", (event) => {
  const form = event.target;
  // A button that only closes its sheet has a method of its own, and never waits.
  const button = event.submitter;
  const method = button?.hasAttribute("formmethod") ? button.formMethod : form.method;
  if (method === "get") return void search(event);
  if (method !== "post" || form.matches(".theme-switch, .theme-choice")) return;
  if (unchecked && answers(form)) {
    toast(unchecked === "failed" ? CANT_CHECK : "One moment: Stealth is checking that this page is up to date.", "waiting");
    if (!refreshing) refresh(); // the check was given up for another page that never came
    return void event.preventDefault();
  }
  settle(); // not on to a page clicked just before
  if (!ourTurn(form, button)) return void event.preventDefault();
  if (form.dataset.sent) return void event.preventDefault();
  queueMicrotask(() => {
    if (event.defaultPrevented) return;
    form.dataset.sent = "1";
    form.setAttribute("aria-busy", "true");
    changing();
    // A download leaves this page where it is, so its button must work again; and nothing
    // stays shut for good if the answer never comes. But for what can't be undone: that stays
    // shut until the page changes, since the first press may still be going through.
    const sending = (form.sending = {});
    setTimeout(
      () => {
        if (form.sending !== sending || !("sent" in form.dataset)) return; // a later press's
        if (isFinal(form)) {
          return void toast("This is taking a while. There's no need to press the button again.", "waiting");
        }
        delete form.dataset.sent;
        form.removeAttribute("aria-busy");
      },
      "download" in form.dataset ? 1500 : 20000,
    );
    try {
      // Where the person was, in case the answer is "that didn't work" and they come back.
      const place = [...document.forms].indexOf(form);
      sessionStorage.setItem("stealth-place", `${location.pathname} ${place}`);
      const done = event.submitter?.dataset.done || form.dataset.done;
      if (done) sessionStorage.setItem("stealth-done", done);
    } catch {
      // no storage: the page that follows still shows the change
    }
  });
});
addEventListener("pageshow", (event) => {
  // Back to a page kept in memory: its forms may be used again.
  document.querySelectorAll("form[data-sent]").forEach((form) => {
    delete form.dataset.sent;
    form.removeAttribute("aria-busy");
  });
  // Back from "that didn't work": the keyboard is where it was, in the form to put right.
  let place = "";
  try {
    place = sessionStorage.getItem("stealth-place") || "";
    if (!document.querySelector("main [role='alert'] .empty, [data-busy-now]")) sessionStorage.removeItem("stealth-place");
  } catch {
    // no storage
  }
  const back = event.persisted || performance.getEntriesByType("navigation")[0]?.type === "back_forward";
  const [path, index] = place.split(" ");
  // (Back from "that didn't work" is the exception: what was entered is there to put right.)
  if (back && path !== location.pathname) asSaved(document);
  sayAllUnsaved(); // the browser puts back what was typed by itself
  if (!back || path !== location.pathname || document.activeElement !== document.body) return;
  const form = document.forms[Number(index)];
  const field =
    form?.querySelector("input:not([type=hidden], [type=radio], [type=checkbox]), textarea, select") ||
    form?.querySelector("input:not([type=hidden]), button");
  if (field && field.offsetParent !== null) field.focus({ preventScroll: true });
});

// Copy an error report. Without this, the details are still in a selectable text box.
async function copyText(button) {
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
}

// Sheets: a button with data-open="id" opens <dialog id="id">. Buttons inside with
// value="cancel" in a method="dialog" form close it, with no script needed.
function openSheet(id) {
  const dialog = document.getElementById(id);
  if (!dialog || !dialog.showModal || dialog.open) return;
  dialog.showModal();
  turnWait?.place();
  dialog.dataset.opened = String(performance.now());
}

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
    `<span class="glyph tone-${tone}"><svg class="icon" aria-hidden="true"><use href="${ICONS}#${icons[tone] || "info"}"></use></svg></span>` +
    `<p></p><button class="button plain small icon-only" type="button" aria-label="Dismiss">` +
    `<svg class="icon s" aria-hidden="true"><use href="${ICONS}#x"></use></svg></button>`;
  item.querySelector("p").textContent = text;
  const dismiss = () => {
    item.classList.add("leaving");
    item.addEventListener("animationend", () => item.remove(), { once: true });
  };
  item.querySelector("button").addEventListener("click", dismiss);
  stack.append(item);
  setTimeout(dismiss, 6000);
}
const sayDone = () => {
  let done = null;
  try {
    if (sessionStorage.getItem("stealth-called-off")) {
      sessionStorage.removeItem("stealth-called-off");
      toast("You left that page before it was done, so nothing was changed.", "waiting");
    }
  } catch {
    // no storage
  }
  if (document.querySelector("[data-busy-now]")) return; // it hasn't happened yet: keep it
  try {
    done = sessionStorage.getItem("stealth-done");
    sessionStorage.removeItem("stealth-done");
  } catch {
    // no storage
  }
  // Not on an error page, or one that says the answer wasn't used: the action didn't happen.
  if (done && !document.querySelector("main [role='alert'] .empty, main [data-not-done]")) toast(done);
};

// Appearance. The server keeps the choice and writes it into every page; this only saves the
// trip: it tells the server, then changes the colours in place. The whole window changes as one
// picture (a view transition) with every other transition paused, so nothing lags behind.
const theme = (() => {
  const root = document.documentElement;
  let running = null; // the change on screen now, if any
  let sending = null; // the save on its way: a newer choice cancels it, so the last one wins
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
  // The choice not yet known to be saved. It outlives the page: if you move on before the save
  // lands (or it fails), the next page shows it at once (first.js, `arrive`) and saves it again.
  const PENDING = "stealth-theme";
  const pending = (value) => {
    try {
      if (value === undefined) return sessionStorage.getItem(PENDING);
      if (value === null) sessionStorage.removeItem(PENDING);
      else sessionStorage.setItem(PENDING, value);
    } catch {
      // no storage: the save below still goes
    }
    return null;
  };
  const save = (theme, csrf) => {
    pending(theme);
    sending?.abort();
    const mine = (sending = new AbortController());
    fetch("/settings/theme", {
      method: "POST",
      headers: { "X-Requested-With": "stealth" },
      body: new URLSearchParams({ csrf, theme }),
      keepalive: true, // finish even if the page is left meanwhile
      signal: mine.signal,
    })
      .then((response) => {
        if (response.ok && sending === mine && pending() === theme) pending(null);
      })
      .catch(() => {})
      .finally(() => {
        if (sending === mine) sending = null;
      });
  };
  let chosen = null; // the newest choice: whatever runs late shows this, never an older one
  let last = -Infinity; // when the last choice was made
  const apply = (theme, csrf) => {
    save(theme, csrf);
    chosen = theme;
    // Trying the choices one after another: each shows at once, with no fade. A fade shows its
    // choice only when the browser gets round to it, which on a slow computer is a while.
    const again = performance.now() - last < 1000;
    last = performance.now();
    if (running) {
      // A second click while the first is still fading: finish that one at once and show this
      // one straight away. A browser may run the first one's change after this line; it shows
      // the newest choice too, so the order they run in can't matter.
      running.skipTransition();
      show(theme);
      return;
    }
    root.classList.add("theme-changing");
    const done = (mine) => {
      if (running === mine) {
        running = null;
        root.classList.remove("theme-changing");
      }
    };
    if (!document.startViewTransition || still.matches || again) {
      show(theme);
      const mine = (running = { skipTransition() {} });
      requestAnimationFrame(() => requestAnimationFrame(() => done(mine)));
      return;
    }
    const mine = (running = document.startViewTransition(() => show(chosen)));
    mine.ready.catch(() => {}); // skipped by a faster click: expected, not an error
    mine.finished.then(() => done(mine), () => done(mine));
  };
  const token = () => document.querySelector('.theme-switch input[name="csrf"]')?.value;
  const saveAgain = () => {
    if (pending() && !sending && token()) save(pending(), token());
  };
  if (pending() && token()) {
    show((chosen = pending()));
    saveAgain();
  }
  document.addEventListener("submit", (event) => {
    if (!event.target.matches(".theme-switch") || !event.submitter?.value) return;
    event.preventDefault();
    apply(event.submitter.value, token());
  });
  document.addEventListener("change", (event) => {
    const form = event.target.closest(".theme-choice");
    if (form) apply(event.target.value, form.querySelector('input[name="csrf"]').value);
  });
  return {
    // A page put in place shows the choice made in this window, whatever the server knew when it
    // wrote the page; if none has been made, the server's.
    arrive(fresh) {
      if (chosen) show(chosen);
      else if (fresh) show(fresh.documentElement.dataset.theme || "system");
      saveAgain();
    },
  };
})();

// A tick taken off a letter that waits for an OK, or put back, is kept by Stealth the moment it
// changes (`data-hold`), so the letter is still unticked however this page is come back to: by
// the menu, in another window, or after Stealth has been closed. Each change goes at once, with
// this document's own name and a count, so that Stealth can drop one that arrives after a later
// one, or twice. The box's `checked` attribute is always what Stealth last said it has. A change
// that can't be saved is said, and the page is read again, so that the box shows what Stealth
// has and not a guess: the change may have been saved and only its answer lost.
// Taking a tick off is tried three times, and once more as the page goes: late, it can only
// hold a letter back. Putting one back is tried once: late, it could let go a letter that was
// unticked somewhere else in the meantime.
const CANT_HOLD = "Stealth couldn't save that tick. This page shows what it has: change it again if that's wrong.";
const HOLD_BOXES = "form[data-hold] input[type=checkbox][name=broker]";
const holdPage = Array.from(crypto.getRandomValues(new Uint8Array(12)), (byte) => byte.toString(16)).join("");
const holds = new Map(); // a company: its newest change, until Stealth has it
const holdLatest = new Map(); // a company: the count of the newest change made here
const holdSaved = new Map(); // a company: that newest change, once Stealth has said it has it
const holdFailed = new Map(); // a company: that count, if that change couldn't be saved
const askedAt = new WeakMap(); // a copy of a page: when Stealth was asked for it
let holdCount = 0;
document.addEventListener("change", (event) => {
  const box = event.target;
  if (!box.matches?.(HOLD_BOXES)) return;
  const form = box.form;
  const wanted = box.checked;
  const n = ++holdCount;
  const body = new URLSearchParams({
    csrf: form.querySelector('input[name="csrf"]')?.value,
    broker: box.value,
    held: wanted ? "no" : "yes",
    page: holdPage,
    n: String(n),
  });
  const mine = { url: form.dataset.hold, body, again: !wanted };
  holds.set(box.value, mine);
  holdLatest.set(box.value, n);
  (async () => {
    for (let tries = 0; tries < (mine.again ? 3 : 1); tries++) {
      if (tries) await pauseFor(1500);
      if (holds.get(box.value) !== mine) return; // changed again since: that one counts
      const answer = await fetch(mine.url, {
        method: "POST",
        headers: { "X-Requested-With": "stealth" },
        body,
        keepalive: true, // finish even if the page is left meanwhile
      }).catch(() => null);
      if (answer?.ok) {
        // An answer about a change that isn't the newest made here says nothing: the newest
        // one's own answer does, and Stealth drops an older one that reaches it later. Unless
        // the newest couldn't be saved: then this one may have been saved after the page was
        // read again, so it is read once more.
        if (holdLatest.get(box.value) !== n) {
          if (holdFailed.get(box.value) === holdLatest.get(box.value) && box.isConnected) refresh();
          return;
        }
        holdSaved.set(box.value, { at: performance.now(), checked: wanted });
        box.toggleAttribute("checked", wanted); // what Stealth has now
        box.checked = wanted;
        if (holds.get(box.value) === mine) holds.delete(box.value);
        return;
      }
    }
    if (holds.get(box.value) !== mine) return;
    holds.delete(box.value);
    holdFailed.set(box.value, n);
    box.checked = box.defaultChecked; // on this page or one kept to go back to
    toast(CANT_HOLD, "action");
    if (box.isConnected) refresh(); // and ask what Stealth has: a page gone back to does anyway
  })();
});
addEventListener("pagehide", () => {
  for (const { url, body, again } of holds.values()) if (again) navigator.sendBeacon?.(url, body);
});
// A page that is put on screen again shows what Stealth has, not what this window last showed:
// the tick may have been changed in another window since. `fresh` is the copy of the page just
// put in place; one asked for before a change made here was saved doesn't know of that change.
function showHeld(fresh) {
  const asked = askedAt.get(fresh) ?? Infinity;
  for (const box of document.querySelectorAll(HOLD_BOXES)) {
    if (holds.has(box.value)) continue; // being saved: its answer says what Stealth has
    const saved = holdSaved.get(box.value);
    if (saved && saved.at >= asked) box.toggleAttribute("checked", saved.checked);
    box.checked = box.defaultChecked;
  }
}

// Numbers count to their value only when that says something: from nought as Stealth opens, and
// from the old figure when one has changed since this page was last seen. Otherwise they're just
// there. The final number is always in the page already.
const count = (() => {
  const running = new Map(); // numbers on their way, and what each ends on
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
    running.set(el, `${target}${suffix}`);
    let start;
    const step = (now) => {
      if (el.counting !== token) return; // a newer figure took over
      start ??= now;
      const t = Math.min((now - start) / 400, 1);
      el.firstChild.nodeValue = `${Math.round(from + ease(t) * (target - from))}${suffix}`;
      if (t < 1) return void requestAnimationFrame(step);
      delete el.counting;
      running.delete(el);
    };
    requestAnimationFrame(step);
  };
  addEventListener("stealth-leave", () => {
    for (const [el, last] of running) {
      delete el.counting;
      el.firstChild.nodeValue = last;
    }
    running.clear();
  });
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
document.documentElement.classList.add("counted");

// Change what's on screen into another copy of the same page, in place, touching only what
// differs: where you've scrolled to, what has focus and which sections are open all stay.
const morph = (() => {
  const KEEP = new Set(["open", "data-shown"]); // the reader's own doing, not the server's
  // A row is the company it leads to: one that goes must not hand its place (and the reader's
  // focus) to the next.
  const lead = (node) =>
    node.getAttribute("href") ||
    (node.matches("li") && node.querySelector("a[href]")?.getAttribute("href")) ||
    "";
  const kind = (node) =>
    node.nodeType === Node.ELEMENT_NODE
      ? // "fresh" is this script's own mark on a new row: the server's copy never has it.
        `${node.nodeName} ${node.id} ${[...node.classList].filter((c) => c !== "fresh").join(" ")} ${node.getAttribute("aria-labelledby") || ""} ${lead(node)}`
      : `${node.nodeType}`;
  const same = (a, b) => kind(a) === kind(b);
  const attributes = (old, fresh) => {
    for (const { name } of [...old.attributes]) {
      if (name === "tabindex" && old === landed) continue; // it has the keyboard's place
      if (!fresh.hasAttribute(name) && !KEEP.has(name)) old.removeAttribute(name);
    }
    for (const { name, value } of [...fresh.attributes]) {
      if (KEEP.has(name) && old.localName === "details") continue;
      if (name === "value" && old === document.activeElement) continue;
      if (name === "class" && old.classList.contains("fresh")) continue;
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
    // Pair each new child with the next old one of the same kind, so a block that has gone
    // (or come) doesn't make every block after it look new: those keep their state.
    const before = [...old.childNodes];
    let at = 0;
    for (const next of fresh.childNodes) {
      // Only an element is looked for further on. The blank text between blocks is all alike:
      // looking ahead for it would pair with the blank after the next block, and so throw that
      // block away and build it again (shut, unfocused and faded in as if new).
      let found = at;
      if (next.nodeType !== Node.ELEMENT_NODE) {
        if (!before[at] || before[at].nodeType !== next.nodeType) found = before.length;
      } else {
        while (found < before.length && !same(before[found], next)) found++;
      }
      if (found < before.length) {
        for (; at < found; at++) before[at].remove();
        morph(before[at++], next);
        continue;
      }
      const added = document.importNode(next, true);
      if (added.nodeType === Node.ELEMENT_NODE && old.matches(".timeline, .rows, .tasks")) {
        added.classList.add("fresh");
      }
      old.insertBefore(added, before[at] ?? null);
    }
    for (; at < before.length; at++) before[at].remove();
  };
  return morph;
})();
const LIVE = 'meta[name="stealth-live"]';
function update(fresh) {
  // Hold on to what the reader is looking at: the first block on screen stays where it is,
  // whatever came or went above it.
  // (Several candidates, in case the first is one of the blocks that goes; hidden ones have
  // no place on screen and can't be held on to.)
  const seen = [...document.querySelectorAll("main > *, main > * > *, main li, main tr")]
    .filter((el) => el.offsetParent !== null && el.getBoundingClientRect().top >= 0)
    .slice(0, 12)
    .map((el) => [el, el.getBoundingClientRect().top]);
  // The sidebar is left alone while it already shows the page being gone to.
  for (const part of ["main", ".toolbar-start", ...(ahead() ? [] : [".sidebar .nav"])]) {
    const old = document.querySelector(part);
    const next = fresh.querySelector(part);
    if (old && next) morph(old, next);
  }
  const [held, was] = seen.find(([el]) => el.isConnected && el.offsetParent !== null) || [];
  if (held && scrollY > 0) scrollBy(0, held.getBoundingClientRect().top - was);
  document.title = fresh.title;
  document.body.className = fresh.body.className;
  showHeld(fresh);
  count(false);
  follow(fresh);
}
// Whether the page follows work in progress is said in its head, so that part is kept true too.
function follow(fresh) {
  document.querySelector(LIVE)?.remove();
  const meta = fresh?.querySelector(LIVE);
  if (meta) document.head.append(document.importNode(meta, true));
}

// Pages that follow work in progress (a running check, a job, waiting for Google) are fetched
// again every few seconds and updated in place. Only the page on screen is followed: leaving it
// ends that, and an answer still on its way is then ignored.
const live = (() => {
  let timer = null;
  let mine = null;
  const start = () => {
    clearTimeout(timer);
    const every = Number(document.querySelector(LIVE)?.content);
    const token = (mine = every ? {} : null);
    if (!every) return;
    const again = () => {
      if (mine === token) timer = setTimeout(tick, every * 1000);
    };
    const tick = async () => {
      if (document.hidden) return void again();
      let response;
      let text;
      const asked = performance.now();
      try {
        response = await fetch(location.href, {
          headers: { "X-Requested-With": "stealth" },
          signal: AbortSignal.timeout(15000), // an answer that never comes mustn't end the updates
        });
        text = await response.text();
      } catch {
        return void again(); // Stealth is busy or restarting, or it was cut off: ask again
      }
      if (mine !== token) return; // no longer on that page
      if (ahead()) return void again(); // about to go somewhere else: leave it be
      const there = new URL(response.url);
      if (response.redirected && there.pathname !== location.pathname) {
        location.replace(response.url); // the work is over and the page has moved on
        return;
      }
      if (!response.ok) return void again();
      const fresh = new DOMParser().parseFromString(text, "text/html");
      askedAt.set(fresh, asked);
      if (!sameWhose(fresh)) return void afresh();
      update(fresh);
      if (document.querySelector(LIVE)) again();
      else mine = null; // finished: the page now says so, and stays put
    };
    again();
  };
  const end = () => {
    clearTimeout(timer);
    mine = null;
  };
  addEventListener("stealth-leave", end);
  return { start, end };
})();

// Going from page to page ----------------------------------------------------------------------
//
// A click fetches the next page, whole, just as the browser would, and puts its content in place
// of the old: the sidebar never goes, so it can't blink, lose its place or miss a click. Anything
// out of the ordinary (an error, a download, the setup steps, no answer) is left to the browser.
//
// Back and forward show the page as it was left, at once, then bring it up to date. Those pages
// are kept in this window's memory only, never in anything the browser writes to disk; the
// browser's own history holds a meaningless id for each. They are gone as soon as a form is sent.
const KEPT = 20;
const SLOW = 120; // ms before the old page dims
const TOO_SLOW = 4000; // ms before the browser is left to it
const WHOLE = /^\/(auth|static|setup|settings\/google)(\/|$)|\.(zip|pdf|txt)$|\/(image|picture)$/;

const kept = new Map(); // history entry's id: the page as it was left there
const address = (at = location) => at.pathname + at.search;
const newEntry = () => {
  const id = Math.random().toString(36).slice(2, 10);
  history.replaceState({ page: id }, "");
  return id;
};
const chosenLink = (root) =>
  root.querySelector('.sidebar .nav a[aria-current="page"]')?.getAttribute("href") ?? null;

const swaps = !("fullLoad" in document.body.dataset) && !!document.querySelector("main");
let entry = history.state?.page || newEntry(); // the history entry on screen
let shown = address(); // its address
let chosen = chosenLink(document); // its link in the sidebar
let going = null; // the page being fetched, if any
let pressed = false; // a link in the sidebar is held down
let refreshing = null; // the check that a page gone back to is up to date
let slow; // the timer for dimming
// The page on screen is from memory, and what it asks may have been settled since. Until it has
// been fetched again, nothing on it that answers a question or can't be undone can be pressed.
let unchecked = false; // or "failed", once it has been tried
const CANT_CHECK = "Stealth can't check that this page is up to date, so you can't answer on it yet. It's still trying.";
const answers = (form) => !!form.closest("main") && (isFinal(form) || !!form.querySelector('[name="about"]'));
let landed = null; // the heading given focus, so that it can have it
const ahead = () => pressed || going !== null;

// Which inner boxes have been scrolled: they lose their place when taken off the screen.
const scrolled = new Set();
document.addEventListener(
  "scroll",
  (event) => event.target !== document && scrolled.add(event.target),
  { capture: true, passive: true },
);

// Tells a screen reader which page has come: nothing else does when the window stays put.
const said = Object.assign(document.createElement("p"), { className: "visually-hidden" });
said.setAttribute("aria-live", "polite");
document.body.append(said);

// The sidebar's highlight moves to a link at once and slides there. The slide is only for show:
// it runs beside everything else, so nothing waits for it and nothing under it stops working.
function mark(href) {
  const links = [...document.querySelectorAll(".sidebar .nav a")];
  const from = links.find((link) => link.hasAttribute("aria-current"));
  const to = links.find((link) => link.getAttribute("href") === href);
  if (from === to) return;
  let pill = from?.querySelector(".nav-pill");
  const was = pill?.getBoundingClientRect();
  from?.removeAttribute("aria-current");
  if (!to) return void pill?.remove();
  if (!pill) {
    pill = Object.assign(document.createElement("span"), { className: "nav-pill" });
    pill.setAttribute("aria-hidden", "true");
  }
  to.setAttribute("aria-current", "page");
  to.prepend(pill);
  if (!was || still.matches) return;
  const now = pill.getBoundingClientRect();
  pill.animate([{ transform: `translateY(${was.top - now.top}px)` }, { transform: "none" }], {
    duration: 120,
    easing: "cubic-bezier(.22, 1, .36, 1)",
  });
}

// Stop going anywhere. `settle` also puts the sidebar back to the page that is on screen.
function halt() {
  going?.abort();
  going = null;
  clearTimeout(slow);
  const main = document.querySelector("main.leaving");
  main?.classList.remove("leaving");
  main?.removeAttribute("aria-busy");
  if (main?.getAttribute("class") === "") main.removeAttribute("class");
}
function settle() {
  halt();
  pressed = false;
  mark(chosen);
}
// A form is on its way: what comes back may change any page.
function changing() {
  refreshing = null;
  kept.clear();
  history.scrollRestoration = "auto"; // the answer is a new document: Back from it is the browser's
}

// Leave it to the browser: a new document, as if there were no script.
function whole(url, id) {
  going?.abort();
  going = null;
  clearTimeout(slow);
  if (id) return void afresh();
  history.scrollRestoration = "auto";
  location.assign(url);
  // Still here after a while: it was a download.
  setTimeout(() => ahead() || settle(), 3000);
}

// The address on screen, asked for by the browser. (Not `reload`, which may send a form again.)
const afresh = () => location.replace(address());

// Fetch a page to put in place, or null if it isn't one. Throws if there's no answer.
async function pageAt(url, signal) {
  const asked = performance.now();
  const answer = await fetch(url, {
    headers: { "X-Stealth-Nav": "1" },
    credentials: "same-origin",
    cache: "no-store",
    signal,
  });
  const at = new URL(answer.url);
  const html = (answer.headers.get("content-type") || "").startsWith("text/html");
  if (answer.status !== 200 || !html || at.origin !== location.origin) return null;
  if (WHOLE.test(at.pathname)) return null;
  const doc = new DOMParser().parseFromString(await answer.text(), "text/html");
  askedAt.set(doc, asked);
  const main = doc.querySelector("main");
  if (!main || "fullLoad" in doc.body.dataset || main.querySelector("script")) return null;
  // Read with scripts off, so what's for browsers without them came as real elements.
  main.querySelectorAll("noscript").forEach((el) => (el.textContent = el.innerHTML));
  return { doc, at };
}

// The page on screen, as it is now, for when it's gone back to.
function keep() {
  const main = document.querySelector("main");
  const focus = document.activeElement;
  kept.delete(entry);
  kept.set(entry, {
    address: shown,
    main,
    start: [...(document.querySelector(".toolbar-start")?.childNodes || [])],
    title: document.title,
    body: document.body.className,
    link: chosen,
    place: [scrollX, scrollY],
    inner: [...scrolled]
      .filter((el) => main.contains(el))
      .map((el) => [el, el.scrollLeft, el.scrollTop]),
    focus: focus !== main && main.contains(focus) ? focus : null,
  });
  if (kept.size > KEPT) kept.delete(kept.keys().next().value);
}

// A page gone back to shows what its address asks for: a search box or a sort menu that was
// changed on the way out goes back to what the list beside it shows.
function asLeft(main) {
  main.querySelectorAll("form").forEach((form) => form.method === "get" && form.reset());
  asSaved(main);
  main.querySelectorAll(".fresh").forEach((row) => row.classList.remove("fresh")); // new then
}
// A section that is open as its page arrives is simply open: opening is for a press.
function shownOpen(within) {
  within.querySelectorAll("details[open]").forEach((open) => (open.dataset.shown = ""));
}
shownOpen(document);
// A switch says how things are. Gone back to, it shows what is saved: not a change that was
// never saved, nor one that was saved and has been changed again since.
function asSaved(within) {
  within.querySelectorAll("form[data-as-saved]").forEach((form) => form.reset());
}
document.addEventListener(
  "toggle",
  (event) => event.target.open || delete event.target.dataset?.shown,
  true,
);

// Put a page's content on screen in place of the one there.
function put(page) {
  dispatchEvent(new Event("stealth-leave"));
  refreshing = null;
  halt();
  const main = document.querySelector("main");
  landed?.removeAttribute("tabindex");
  landed = null;
  main.querySelectorAll("dialog[open]").forEach((dialog) => dialog.close());
  main.querySelectorAll('input[type="password"]').forEach((input) => (input.value = ""));
  main.querySelectorAll("form[data-sent]").forEach((form) => {
    delete form.dataset.sent;
    form.removeAttribute("aria-busy");
  });
  document.documentElement.classList.remove("arriving"); // only the first page does
  // What was said about the page being left ("Saved") isn't about the next one. Anything else
  // ("You left that page before it was done") is news that is nowhere else: it stays its time.
  document.querySelectorAll(".toasts:not(.static) .toast:has(.tone-good)").forEach((said) => said.remove());
  scrolled.clear();
  unchecked = false;
  shown = page.address;
  chosen = page.link;
  pressed = false;
  mark(chosen); // before the content changes, while there is nothing to lay out again
  shownOpen(page.main);
  main.replaceWith(page.main);
  document.querySelector(".toolbar-start")?.replaceChildren(...page.start);
  document.querySelector('.theme-switch input[name="back"]')?.setAttribute("value", location.pathname);
  document.title = page.title;
  document.body.className = page.body;
}

// Where the keyboard and a screen reader carry on from.
function land(spot) {
  const main = document.querySelector("main");
  const to = spot || main.querySelector("[autofocus]") || main.querySelector("h1") || main;
  if (!to.matches("a[href], button, input, select, textarea, summary, [tabindex]")) {
    to.setAttribute("tabindex", "-1");
    landed = to;
  }
  to.focus({ preventScroll: true });
  if (spot && document.activeElement !== spot) return void land(); // it can't be seen any more
  said.textContent = document.title;
}

// To the place an address names, or else the top.
function toPlace(hash) {
  const spot = hash && document.getElementById(decodeURIComponent(hash.slice(1)));
  if (spot) spot.scrollIntoView();
  else scrollTo(0, 0);
  return spot;
}

// Go to a page. `id` is for back and forward: the history entry it belongs to is there already.
// `field`: the name of the box to carry on in, after a search.
async function go(url, id, field) {
  halt();
  refreshing = null;
  if (id) live.end(); // the address is the next page's already
  const mine = (going = new AbortController());
  slow = setTimeout(() => {
    const main = document.querySelector("main");
    main.classList.add("leaving");
    main.setAttribute("aria-busy", "true");
  }, SLOW);
  const late = setTimeout(() => mine.abort(), TOO_SLOW);
  const found = await pageAt(url, mine.signal).catch(() => null);
  clearTimeout(late);
  if (going !== mine) return; // a later click took over
  if (!found || !sameWhose(found.doc)) return void whole(url, id);
  const { doc, at } = found;
  const hash = new URL(url).hash;
  const typing = document.activeElement;
  const typed = field && typing?.name === field && typing.localName === "input" ? typing.value : null;
  halt();
  keep();
  if (id) {
    entry = id;
    if (address(at) !== address()) history.replaceState({ page: id }, "", address(at) + hash);
  } else {
    history.scrollRestoration = "manual"; // for the page being left, and handed on to the next
    history.pushState(null, "", address(at) + hash);
    entry = newEntry();
  }
  put({
    address: address(at),
    main: doc.querySelector("main"),
    start: [...(doc.querySelector(".toolbar-start")?.childNodes || [])],
    title: doc.title,
    body: doc.body.className,
    link: chosenLink(doc),
  });
  for (const part of [".toolbar-end", ".sidebar .nav"]) {
    const [old, next] = [document.querySelector(part), doc.querySelector(part)];
    if (old && next) morph(old, next);
  }
  follow(doc);
  const spot = toPlace(hash);
  const box = !spot && field && document.querySelector(`main form [name="${CSS.escape(field)}"]`);
  land(spot || box);
  if (box && typeof box.value === "string" && box.setSelectionRange) {
    if (typed !== null && box.localName === "input") box.value = typed; // typed since it was sent
    try {
      box.setSelectionRange(box.value.length, box.value.length); // carry on typing at the end
    } catch {
      // not a box with a caret
    }
  }
  begin(doc);
}

// A page gone back to is on screen as it was left: now see whether it still is. The same for the
// page on show when its own link is pressed.
async function refresh() {
  const mine = (refreshing = {});
  while (refreshing === mine) {
    try {
      const found = await pageAt(location.href, AbortSignal.timeout(15000));
      if (refreshing !== mine) return; // no longer on that page
      if (!found) return void afresh(); // gone, or not to be shown like this
      if (address(found.at) !== address()) return void location.replace(found.at.href);
      if (!sameWhose(found.doc)) return void afresh();
      update(found.doc);
      unchecked = false;
      return void begin(found.doc);
    } catch {
      // Stealth is busy or restarting: what's on screen stays, and it's asked again.
      if (refreshing !== mine) return;
      if (unchecked === true && [...document.forms].some(answers)) toast(CANT_CHECK, "waiting");
      if (unchecked) unchecked = "failed";
    }
    await pauseFor(2000);
  }
}

addEventListener("popstate", (event) => {
  const id = event.state?.page;
  if (!id && address() === shown) return void (entry = newEntry()); // to a place on this page
  const page = kept.get(id);
  settle();
  if (page?.main === document.querySelector("main") || (!page && address() === shown)) {
    // Another place on the page that is on screen.
    keep();
    entry = id;
    if (page) scrollTo(...page.place);
    else toPlace(location.hash);
    return;
  }
  if (!page) return void go(location.href, id || newEntry());
  keep();
  entry = id;
  asLeft(page.main);
  put(page);
  unchecked = true;
  follow(null); // up to date in a moment, and followed again if there's anything to follow
  theme.arrive(null);
  scrollTo(...page.place);
  page.inner.forEach(([el, left, top]) => el.scrollTo(left, top));
  land(page.focus);
  lookAgain();
  refresh();
});

// Whether a press on a link is ours to answer.
const plain = (event) => !event.defaultPrevented && event.button === 0 && !modified(event);
const ours = (link) =>
  (!link.target || link.target === "_self") &&
  !link.hasAttribute("download") &&
  !("full" in link.dataset) &&
  link.origin === location.origin &&
  !WHOLE.test(link.pathname);

// The sidebar answers as the pointer goes down, before anything has been asked for.
document.addEventListener("pointerdown", (event) => {
  const link = event.target.closest?.(".sidebar a[href]");
  if (!link || !plain(event)) return;
  pressed = true;
  mark(link.getAttribute("href"));
});
for (const end of ["pointerup", "pointercancel"]) {
  // The click, if this was one, comes first.
  document.addEventListener(end, () => {
    if (pressed) setTimeout(() => pressed && letGo());
  });
}
function letGo() {
  pressed = false;
  mark(going ? going.link : chosen);
}

document.addEventListener("click", (event) => {
  const link = event.target.closest?.("a[href]");
  if (!link || !plain(event) || !ours(link)) return;
  const here = address(link) === shown && shown === address();
  if (here && link.hash) {
    settle();
    if (swaps) keep(); // where the reader was, before the browser moves to the place
    return;
  }
  pressed = false;
  mark(link.closest(".sidebar") ? link.getAttribute("href") : chosen);
  // With a form on its way, the browser has to be the one to drop it and go here instead.
  const sending = [...document.querySelectorAll("form[data-sent]:not([data-download])")];
  if (!swaps || sending.some((form) => !form.closest("dialog:not([open])"))) return;
  event.preventDefault();
  if (here) {
    // The page on screen, asked for again: to its top at once, and brought up to date in place,
    // with no new step in the history and nothing typed or opened on it lost.
    settle();
    scrollTo(0, 0);
    return void refresh();
  }
  go(link.href);
  going.link = link.closest(".sidebar") ? link.getAttribute("href") : chosen;
});

// Searching and filtering: the same, with the form's answers in the address.
function search(event) {
  const form = event.target;
  const url = new URL(form.getAttribute("action") || location.pathname, location.href);
  if (!swaps || event.defaultPrevented || "busy" in form.dataset) return;
  if (url.origin !== location.origin || WHOLE.test(url.pathname)) return;
  event.preventDefault();
  url.search = new URLSearchParams(new FormData(form));
  const at = document.activeElement;
  const field = form.contains(at) && at.matches("input:not([type=submit]), select") && at.name;
  go(url.href, address(url) === address() ? entry : undefined, field); // the same again: no new entry
}

// What a page needs as it's put on screen: the first of a document, and every one after.
function begin(fresh) {
  document.querySelectorAll("[data-back]").forEach((button) => (button.hidden = history.length < 2));
  putBackTyped();
  showHeld(fresh);
  sayAllUnsaved();
  sayDone();
  if (fresh) {
    theme.arrive(fresh);
    document.documentElement.toggleAttribute(
      "data-ask-for-update",
      fresh.documentElement.hasAttribute("data-ask-for-update"),
    );
    lookAgain();
    count(false);
  }
  live.start();
  offerUpdate();
}

// "Stealth X is available. Install now?" The check runs as Stealth starts, so the first page can
// load before the answer's in: ask again for a while. Settings has the same choice as a plain button.
// Asked by one page at a time, and the sheet goes with the page it came up on.
let asking = false;
function offerUpdate() {
  if (asking || !("askForUpdate" in document.documentElement.dataset)) return;
  const busy = () => document.body.classList.contains("refreshing");
  if (busy() || location.pathname.startsWith("/setup") || !window.HTMLDialogElement) return;
  asking = true;
  let tries = 40;
  const ask = async () => {
    const response = await fetch("/updates/offer").catch(() => null);
    if (response?.status === 202 && --tries > 0) return void setTimeout(ask, 4000);
    asking = false;
    if (response?.status !== 200) return;
    const offer = new DOMParser().parseFromString(await response.text(), "text/html");
    const sheet = offer.querySelector("dialog");
    // Never on top of another sheet, or in the middle of work: a later page will offer it.
    if (!sheet || busy() || document.querySelector("dialog[open]")) return;
    document.body.append(sheet);
    const gone = () => sheet.remove();
    addEventListener("stealth-leave", gone, { once: true });
    // "Not now", Escape and a click outside all close it, and all mean not until the next launch.
    sheet.addEventListener("close", () => {
      removeEventListener("stealth-leave", gone);
      const csrf = sheet.querySelector('input[name="csrf"]').value;
      fetch("/updates/later", { method: "POST", body: new URLSearchParams({ csrf }) });
      document.documentElement.removeAttribute("data-ask-for-update");
      sheet.remove();
    });
    sheet.showModal();
    turnWait?.place();
  };
  ask();
}

begin();

// A page reached by the browser is at its top, or at the place in its address; one gone back to
// is where it was left. Once it's there, moving about in this window is up to this script.
const byBack = performance.getEntriesByType("navigation")[0]?.type === "back_forward";
if (!byBack) history.scrollRestoration = "manual";
else addEventListener("load", () => setTimeout(() => (history.scrollRestoration = "manual")));
addEventListener("pagehide", () => kept.clear());
addEventListener("pageshow", (event) => {
  if (!event.persisted) return;
  // The browser kept the whole page in memory and shows it as it was: see whether it still is.
  settle();
  if (!swaps) return;
  unchecked = true;
  refresh();
});

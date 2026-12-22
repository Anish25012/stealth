// Runs before the page is drawn. The first page of a session "arrives" (its blocks rise into
// place, its numbers count up); every page after that is simply there.
(() => {
  try {
    if (sessionStorage.getItem("stealth-open")) return;
    sessionStorage.setItem("stealth-open", "1");
  } catch {
    return; // no storage: no arrival, rather than one on every page
  }
  document.documentElement.classList.add("arriving");
})();

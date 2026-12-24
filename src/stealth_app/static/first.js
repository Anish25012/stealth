// Runs before the page is drawn. The first page of a session "arrives" (its blocks rise into
// place, its numbers count up); every page after that is simply there.
(() => {
  const root = document.documentElement;
  try {
    // A light-or-dark choice made on the last page whose save hadn't landed when it was left.
    const theme = sessionStorage.getItem("stealth-theme");
    if (theme === "system") delete root.dataset.theme;
    else if (theme === "dark" || theme === "light") root.dataset.theme = theme;
  } catch {
    // no storage: the server's choice stands
  }
  try {
    if (sessionStorage.getItem("stealth-open")) return;
    sessionStorage.setItem("stealth-open", "1");
  } catch {
    return; // no storage: no arrival, rather than one on every page
  }
  root.classList.add("arriving");
  // Numbers wait, unseen, for the count-up to start, so they never show, drop to 0 and return.
  // If the main script never runs, they appear anyway.
  setTimeout(() => root.classList.add("counted"), 3000);
})();

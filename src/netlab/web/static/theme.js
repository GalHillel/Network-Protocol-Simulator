// Runs before the first paint, so the page never flashes in the wrong theme.
const saved = localStorage.getItem("netlab-theme");
document.documentElement.dataset.theme =
  saved || (matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark");

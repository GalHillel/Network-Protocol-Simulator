import { $, $$, attempt, icon } from "./dom.js";
import { get, listen } from "./api.js";
import { Demo } from "./demo.js";
import { LabView } from "./lab.js";
import { Recording } from "./recording.js";
import { RunsView } from "./runs.js";
import { ServicesView } from "./services.js";

const recordings = new Map(); // run id -> Recording
const state = await get("state");
const lab = new LabView(state, recordings);
const services = new ServicesView(state);

/** The recording of a run, with all of its events. */
async function load(brief) {
  const known = recordings.get(brief.id);
  if (known && (known.complete || known.running)) return known;
  const { events, ...fresh } = await get(`runs/${brief.id}`);
  const recording = new Recording(fresh);
  for (const event of events) recording.add(event);
  recording.complete = true;
  recordings.set(brief.id, recording);
  return recording;
}

const runs = new RunsView(lab, recordings, load);
new Demo(lab, state.scenarios);

listen((message) => {
  if (message.type === "service") { services.event(message.event); return; }
  if (message.type === "event") { recordings.get(message.run)?.add(message.event); return; }
  const { run: brief } = message;
  let recording = recordings.get(brief.id);
  if (!recording) {
    if (brief.status !== "running") return; // opened from a file: `load` brings its events
    recording = new Recording(brief);
    recordings.set(brief.id, recording);
  }
  recording.brief = brief;
  if (brief.status !== "running") recording.complete = true;
  lab.changed(recording);
  runs.draw();
}, (online) => { $("#connection").hidden = online; });

// -- views and theme -------------------------------------------------------------

function show() {
  const name = location.hash.slice(1);
  const view = name === "runs" || name === "services" ? name : "lab";
  for (const section of $$("main > section")) section.hidden = section.id !== `view-${view}`;
  for (const link of $$(".bar nav a")) {
    if (link.hash === `#${view}`) link.setAttribute("aria-current", "page"); else link.removeAttribute("aria-current");
  }
  if (view === "runs") { runs.draw(); attempt(() => runs.saved())(); }
  if (view === "services") services.refresh();
}
addEventListener("hashchange", show);

function setTheme(theme) {
  document.documentElement.dataset.theme = theme;
  $("#theme").replaceChildren(icon(theme === "dark" ? "sun" : "moon"));
  lab.stage.readColors();
  runs.draw();
}
$("#theme").addEventListener("click", () => {
  const theme = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  localStorage.setItem("netlab-theme", theme);
  setTheme(theme);
});
setTheme(document.documentElement.dataset.theme);
show();

// Runs from before the page was opened.
const earlier = state.runs.filter((brief) => brief.status !== "running");
await Promise.all(earlier.map((brief) => attempt(load)(brief)));
runs.draw();
document.documentElement.dataset.ready = "yes";

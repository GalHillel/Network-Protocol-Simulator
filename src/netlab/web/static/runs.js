// All runs of this session, saved runs, and the comparison between them.

import { $, attempt, bytes, color, el, icon, speed, toast } from "./dom.js";
import { get, post, remove, upload } from "./api.js";
import { bars, lineChart } from "./charts.js";
import { linkText, sentence } from "./lab.js";
import { Progress } from "./recording.js";

const TONES = ["m1", "m2", "m3", "m4"];
const FAULTS = ["loss", "ack_loss", "burst", "outage_after", "duplicate", "reorder"];

export class RunsView {
  constructor(lab, recordings, load) {
    this.lab = lab;
    this.recordings = recordings;
    this.load = load;
    this.chosen = [];
    $("#race").addEventListener("click", attempt(() => this.race()));
    $("#import").addEventListener("change", attempt(async (event) => {
      const [file] = event.target.files;
      if (!file) return;
      const brief = await upload("import", file);
      event.target.value = "";
      await this.show(brief);
    }));
  }

  async show(brief) {
    this.lab.open(await this.load(brief));
    location.hash = "#lab";
  }

  /** The same file on the same link with every method, one after the other. */
  async race() {
    const button = $("#race");
    button.disabled = true;
    try {
      const plan = this.lab.plan();
      const profile = this.lab.state.profiles[plan.profile] ?? plan.profile;
      const methods = [["rudp", 1], ["rudp", 8], ["rudp", 32]];
      // The link cannot lose a TCP segment. Putting TCP beside a lossy RUDP run would
      // compare two different networks.
      if (!FAULTS.some((fault) => profile[fault])) methods.push(["http", 1]);
      this.chosen = [];
      for (const [protocol, window] of methods) {
        const brief = await post("runs", { ...plan, protocol, window });
        this.chosen.push(brief.id);
      }
      this.draw();
    } finally {
      button.disabled = false;
    }
  }

  draw() {
    if ($("#view-runs").hidden) return;
    const all = [...this.recordings.values()].sort((a, b) => b.brief.started_at - a.brief.started_at);
    const list = $("#run-list");
    if (!all.length) {
      list.replaceChildren(el("p", { class: "nothing" }, "No runs yet. Run an experiment in the lab, or compare the methods here on the link that is chosen there."));
    } else {
      const head = ["Compare", "Experiment", "Result"].map((name) => el("th", {}, name));
      const numbers = ["Time", "Speed", "Lost", "Sent again"].map((name) => el("th", { class: "n" }, name));
      list.replaceChildren(el("div", { class: "scroll" }, el("table", {},
        el("thead", {}, el("tr", {}, ...head, ...numbers, el("th", {}))),
        el("tbody", {}, ...all.map((recording) => this.#row(recording))))));
    }
    this.#compare();
  }

  #row({ id, brief }) {
    const { plan, status, summary: s } = brief;
    const box = el("input", { type: "checkbox", checked: this.chosen.includes(id), disabled: status === "running", "aria-label": "Compare this run" });
    box.addEventListener("change", () => {
      this.chosen = box.checked ? [...this.chosen, id].slice(-4) : this.chosen.filter((other) => other !== id);
      this.draw();
    });
    const name = el("button", { class: "name", type: "button" }, plan.title || brief.method);
    name.addEventListener("click", attempt(() => this.show(brief)));
    const action = (symbol, label, run) => {
      const node = el("button", { class: "icon", type: "button", "aria-label": label, title: label }, icon(symbol));
      node.addEventListener("click", attempt(run));
      return node;
    };
    const actions = status === "running" ? null : el("div", { class: "actions" },
      action("save", "Save on this computer", async () => { await post(`runs/${id}/save`); toast("Saved"); await this.saved(); }),
      action("out", "Export", () => exportDialog(id, plan)),
      action("bin", "Remove from this list", async () => { await remove(`runs/${id}`); this.recordings.delete(id); this.chosen = this.chosen.filter((other) => other !== id); this.draw(); }));
    const cell = (value) => el("td", { class: "n" }, value ?? "");
    return el("tr", {},
      el("td", {}, box),
      el("td", {}, name, el("small", {}, `${plan.title ? `${brief.method}. ` : ""}${plan.profile.name}. ${linkText(plan.profile)} Seed ${plan.seed}.`)),
      el("td", {}, result(brief)),
      cell(s.seconds && `${s.seconds.toFixed(2)} s`), cell(s.goodput_kbps && speed(s.goodput_kbps)), cell(s.dropped), cell(s.retransmissions),
      el("td", {}, actions ?? ""));
  }

  #compare() {
    const box = $("#compare");
    // A run can be chosen a moment before its first message arrives.
    const runs = this.chosen.map((id) => this.recordings.get(id)).filter(Boolean);
    box.hidden = runs.length < 2;
    if (box.hidden) return;
    const oneMethod = runs.every(({ brief }) => brief.method === runs[0].brief.method);
    const label = ({ brief }) => (oneMethod ? `${brief.plan.profile.name}, seed ${brief.plan.seed}` : brief.method);
    const rows = runs.map((recording, i) => {
      const { status, summary, error } = recording.brief;
      const done = status === "done";
      return {
        name: label(recording), value: summary.goodput_kbps, color: color(TONES[i]),
        label: done ? speed(summary.goodput_kbps) : status === "running" ? "Waiting…" : "",
        none: done || status === "running" ? "" : sentence(error),
      };
    });
    const chart = el("div", { class: "chart" });
    const legend = el("div", { class: "legend" }, ...runs.map((recording, i) => el("span", {}, el("i", { vars: { "--c": color(TONES[i]) } }), label(recording))));
    box.replaceChildren(
      el("div", {}, el("h2", {}, "Speed of the file"), bars(rows)),
      el("div", {}, el("h2", {}, "File received over time"), chart, legend),
      el("p", { class: "note fair" }, fairness(runs)));
    lineChart(chart, {
      series: runs.map((recording, i) => ({ name: label(recording), color: color(TONES[i]), kind: "step", points: recording.running ? [] : received(recording) })),
      xMax: Math.max(0.001, ...runs.filter(({ running }) => !running).map((recording) => recording.end)),
      x: (value, exact) => `${exact ? value.toFixed(2) : Number(value.toFixed(2))} s`,
      y: (value) => `${Math.round(value)} KB`,
      empty: "Waiting for the runs",
    });
  }

  async saved() {
    const list = await get("saved");
    const box = $("#saved-list");
    if (!list.length) { box.replaceChildren(el("p", { class: "nothing" }, "Nothing is saved. Use the disk button beside a run.")); return; }
    box.replaceChildren(el("table", {}, el("tbody", {}, ...list.map(({ name, size }) => {
      const when = name.replace(/^(\d{4})(\d\d)(\d\d)-(\d\d)(\d\d)(\d\d).*/, "$1-$2-$3, $4:$5:$6");
      const open = el("button", { class: "name", type: "button" }, when);
      open.addEventListener("click", attempt(async () => this.show(await post(`saved/${name}`))));
      const bin = el("button", { class: "icon", type: "button", "aria-label": `Delete the run of ${when}`, title: "Delete" }, icon("bin"));
      bin.addEventListener("click", attempt(async () => {
        if (!confirm("Delete this saved run from this computer?")) return;
        await remove(`saved/${name}`);
        await this.saved();
      }));
      return el("tr", {}, el("td", {}, open), el("td", { class: "n" }, bytes(size)), el("td", {}, el("div", { class: "actions" }, bin)));
    }))));
  }
}

function received(recording) {
  const progress = new Progress(recording);
  progress.seek(Infinity);
  return progress.delivered.map(([t, n]) => [t, n / 1024]);
}

function fairness(runs) {
  const links = new Set(runs.map(({ plan }) => JSON.stringify(plan.profile)));
  if (links.size > 1) return "These runs used different links, so the bars do not compare the methods alone.";
  if (runs.some(({ plan }) => plan.protocol === "http")) {
    return "The link delays the TCP stream in a relay, so TCP's own congestion control does not feel the delay. This is the best case for TCP.";
  }
  return "HTTP over TCP is not here: this link cannot lose a TCP segment, so the comparison would not be fair.";
}

function result({ status, error }) {
  if (status === "running") return el("span", { class: "state" }, "Running…");
  if (status === "done") return el("span", { class: "state ok" }, icon("ok"), "Verified");
  return el("span", { class: "state bad", title: error }, icon("bad"), status === "cancelled" ? "Stopped" : "Failed");
}

function exportDialog(id, plan) {
  const link = (kind, text) => el("tr", {},
    el("td", {}, el("a", { class: "button", href: `/api/runs/${id}/export?as=${kind}`, download: "" }, kind === "pcapng" ? kind : kind.toUpperCase())),
    el("td", {}, text));
  const rows = [
    link("json", "Everything. Open it here again with “Open a file”."),
    link("csv", "One line for each event, for a spreadsheet."),
  ];
  if (plan.protocol === "rudp") rows.push(link("pcapng", "For Wireshark. The UDP payloads are real. The export adds the IP addresses and UDP headers, and the file says so."));
  const close = el("button", { class: "icon", type: "button", "aria-label": "Close" }, icon("close"));
  const dialog = el("dialog", { class: "small-dialog", "aria-label": "Export this run" },
    el("div", { class: "packet-head" }, el("h2", {}, "Export this run"), close), el("table", {}, el("tbody", {}, ...rows)));
  close.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => dialog.remove());
  document.body.append(dialog);
  dialog.showModal();
}

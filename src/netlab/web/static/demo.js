// The interview demo: five real experiments, one after the other, with a short story.

import { $, $$, color, el, speed, toast } from "./dom.js";
import { bars } from "./charts.js";

// How fast each one is shown. The experiments themselves always run in real time.
const SPEEDS = { clean: 0.2, losses: 0.2, random: 1, window: 0.1, dead: 1 };
const REST = 2600; // a moment to read the result before the next one

export class Demo {
  constructor(lab, scenarios) {
    this.lab = lab;
    this.scenarios = scenarios;
    this.active = false;
    const { player } = lab;
    $("#demo-start").addEventListener("click", () => this.start());
    $("#demo-exit").addEventListener("click", () => this.leave());
    $("#demo-next").addEventListener("click", () => this.#next());
    $("#demo-pause").addEventListener("click", () => player.toggle());
    player.addEventListener("state", () => { $("#demo-pause").textContent = player.playing ? "Pause" : "Continue"; });
    player.addEventListener("ended", () => { if (this.active) this.timer = setTimeout(() => this.#next(), REST); });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && this.active && !document.querySelector("dialog[open]")) this.leave();
    });
    setInterval(() => this.#steps(), 100);
  }

  start() {
    clearTimeout(this.timer);
    location.hash = "#lab";
    if (!this.active) this.before = this.lab.player.speed;
    this.active = true;
    this.at = -1;
    this.runs = [];
    document.body.classList.add("demo");
    $("#finale").hidden = true;
    $("#caption").hidden = false;
    $("#tab-wire").click();
    $("#demo-steps").replaceChildren(...this.scenarios.map(({ title }) => el("li", { title })));
    this.#next();
  }

  leave() {
    clearTimeout(this.timer);
    this.active = false;
    document.body.classList.remove("demo");
    $("#caption").hidden = true;
    $("#finale").hidden = true;
    this.lab.setSpeed(this.before);
  }

  async #next() {
    clearTimeout(this.timer);
    if (!this.active || this.busy) return;
    this.at += 1;
    if (this.at >= this.scenarios.length) { this.#finale(); return; }
    const { key, title, story, plan } = this.scenarios[this.at];
    $("#caption h2").textContent = title;
    $("#caption p").textContent = story;
    this.lab.setSpeed(SPEEDS[key]);
    this.busy = true;
    try {
      this.runs[this.at] = await this.lab.start(plan);
    } catch (error) {
      toast(error.message);
      this.leave();
    } finally {
      this.busy = false;
    }
  }

  #steps() {
    if (!this.active) return;
    const { player } = this.lab;
    $$("#demo-steps li").forEach((step, i) => {
      const now = player.ended ? 1 : player.recording?.running ? 0.04 : player.time / (player.end || 1);
      step.style.setProperty("--done", i < this.at ? 1 : i > this.at ? 0 : now);
    });
  }

  #finale() {
    const results = this.runs.map((id) => this.lab.recordings.get(id)?.brief);
    if (results.some((brief) => !brief || brief.status === "running")) {
      this.timer = setTimeout(() => this.#finale(), 300);
      return;
    }
    const slow = results[2].summary;
    const fast = results[3].summary;
    const lost = results.slice(0, 4).reduce((sum, { summary }) => sum + summary.dropped, 0);
    const verified = results.filter(({ summary }) => summary.verified).length;
    const again = el("button", { class: "button strong", type: "button" }, "Play it again");
    const leave = el("button", { class: "button", type: "button" }, "Open the lab");
    again.addEventListener("click", () => this.start());
    leave.addEventListener("click", () => this.leave());
    const row = (name, summary, tone) => ({
      name, value: summary.seconds, label: `${summary.seconds.toFixed(2)} s`, color: color(tone),
    });
    $("#finale").replaceChildren(el("div", {},
      el("h2", {}, `On the same bad link, a window made the file arrive ${Math.round(slow.seconds / fast.seconds)} times faster`),
      bars([row("One packet at a time", slow, "ctrl"), row("16 packets at a time", fast, "data")]),
      el("p", {}, `These are measured transfer times. The speed went from ${speed(slow.goodput_kbps)} to ${speed(fast.goodput_kbps)}.`),
      el("p", {}, `The link lost ${lost} packets in the first four transfers, and ${verified} of those 4 files have the same SHA-256 as the original. The fifth transfer lost its link. It stopped with an error and kept no broken file.`),
      el("div", { class: "row" }, again, leave)));
    $("#finale").hidden = false;
    again.focus();
  }
}

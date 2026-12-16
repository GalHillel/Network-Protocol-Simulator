// The lab view: the form, the player controls and the panels around the wire.

import { attempt, bytes, count, $, $$, color, el, icon, ms, speed, toast } from "./dom.js";
import { get, post, upload } from "./api.js";
import { lineChart } from "./charts.js";
import { EventLog } from "./log.js";
import { Player } from "./player.js";
import { PIECE, Progress } from "./recording.js";
import { Stage, describe } from "./stage.js";
import { showPacket } from "./packet.js";

const BANDWIDTHS = [0, 128, 256, 512, 1_000, 2_000, 5_000, 10_000, 50_000];
const PERCENT = ["loss", "ack_loss", "duplicate", "reorder"];

export class LabView {
  constructor(state, recordings) {
    this.state = state;
    this.recordings = recordings; // run id -> Recording
    this.player = new Player();
    this.progress = null;
    this.waiting = null; // the run that was started and is not open yet
    this.stage = new Stage(this.player, () => this.progress, (packet) => this.inspect(packet));
    this.log = new EventLog(this.player, (packet) => this.inspect(packet));
    this.form = $("#setup");
    this.#setUpForm();
    this.#setUpPlayer();
    let frame = 0;
    const draw = () => {
      frame += 1;
      if (!$("#view-lab").hidden) this.#draw(frame);
      requestAnimationFrame(draw);
    };
    requestAnimationFrame(draw);
  }

  // -- the form ------------------------------------------------------------------

  #setUpForm() {
    const { form, state } = this;
    const { preset } = form.elements;
    for (const [key, profile] of Object.entries(state.profiles)) preset.append(el("option", { value: key }, profile.name));
    preset.append(el("option", { value: "custom" }, "Custom"));
    preset.value = "lossy";
    this.base = state.profiles.lossy;
    this.#showProfile(this.base);
    this.files(state.files);
    preset.addEventListener("change", () => {
      if (preset.value === "custom") return;
      this.base = state.profiles[preset.value];
      this.#showProfile(this.base);
    });
    for (const slider of $$(".sliders input", form)) slider.addEventListener("input", () => { preset.value = "custom"; });
    form.addEventListener("input", () => this.#labels());
    form.addEventListener("submit", attempt(async (event) => {
      event.preventDefault();
      if (this.running) await post(`runs/${this.running.id}/cancel`);
      else await this.start(this.plan());
    }));
    $("#first-run").addEventListener("click", () => form.requestSubmit());
    $("#upload").addEventListener("change", attempt(async (event) => {
      const [file] = event.target.files;
      if (!file) return;
      const list = await upload(`files/${encodeURIComponent(file.name)}`, file);
      event.target.value = "";
      this.files(list, file.name);
      toast(`${file.name} is ready to send`);
    }));
    this.#labels();
  }

  files(list, chosen) {
    const select = this.form.elements.file;
    const keep = chosen ?? (select.value || this.state.picture);
    select.replaceChildren(...list.map((file) => {
      const label = file.name === this.state.picture ? "Sample picture" : `${file.name} (${bytes(file.size)})`;
      return el("option", { value: file.name }, label);
    }));
    select.value = keep;
  }

  #showProfile(profile) {
    const fields = this.form.elements;
    for (const name of PERCENT) fields[name].value = profile[name] * 100;
    fields.latency_ms.value = profile.latency_ms;
    fields.jitter_ms.value = profile.jitter_ms;
    fields.bandwidth.value = profile.bandwidth_kbps ? BANDWIDTHS.findIndex((value) => value >= profile.bandwidth_kbps) : 0;
    this.#labels();
  }

  #labels() {
    const fields = this.form.elements;
    const text = {
      window: (v) => v,
      bandwidth: (v) => (Number(v) ? speed(BANDWIDTHS[v]).replace(".00", "") : "No limit"),
      latency_ms: (v) => `${v} ms`,
      jitter_ms: (v) => `${v} ms`,
    };
    for (const slider of $$(".slider input", this.form)) {
      slider.parentElement.querySelector("output").textContent = (text[slider.name] ?? ((v) => `${v}%`))(slider.value);
      slider.style.setProperty("--at", `${((slider.value - slider.min) / (slider.max - slider.min)) * 100}%`);
    }
    const method = fields.method.value;
    const { base } = this;
    const custom = fields.preset.value === "custom";
    $("#window-row").hidden = method !== "n";
    const notes = [];
    if (base.outage_after && !custom) {
      notes.push(base.outage_ms
        ? `The link goes down after ${base.outage_after} packets and returns ${base.outage_ms} ms later.`
        : `The link goes down for good after ${base.outage_after} packets.`);
    }
    if (base.burst && !custom) notes.push(`Some losses come in bursts of ${base.burst_length}.`);
    if (method === "http") notes.push("This link can slow a TCP stream down but cannot lose parts of it, so for HTTP only delay and bandwidth apply.");
    $("#link-note").textContent = notes.join(" ");
    $("#link-note").hidden = !notes.length;
  }

  plan() {
    const fields = this.form.elements;
    const method = fields.method.value;
    const preset = fields.preset.value;
    const profile = preset === "custom"
      ? {
        name: "Custom link",
        ...Object.fromEntries(PERCENT.map((name) => [name, Number(fields[name].value) / 100])),
        latency_ms: Number(fields.latency_ms.value),
        jitter_ms: Number(fields.jitter_ms.value),
        bandwidth_kbps: BANDWIDTHS[fields.bandwidth.value],
      }
      : preset;
    return {
      protocol: method === "http" ? "http" : "rudp",
      window: method === "n" ? Number(fields.window.value) : 1,
      file: fields.file.value,
      chunk: Number(fields.chunk.value) || 1200,
      seed: Number(fields.seed.value) || 0,
      profile,
      ...(preset === "blackout" ? { max_retries: 5, idle_timeout: 7 } : {}),
    };
  }

  // -- runs ------------------------------------------------------------------------

  get running() { return [...this.recordings.values()].find((recording) => recording.running); }

  async start(plan) {
    const brief = await post("runs", plan);
    this.waiting = brief.id;
    const known = this.recordings.get(brief.id);
    if (known) this.open(known);
    return brief.id;
  }

  /** Called for every message about a run, which may come before `start` returns. */
  changed(recording) {
    if (recording.id === this.waiting) this.open(recording);
    if (recording === this.player.recording) this.#head();
    this.#button();
  }

  open(recording, options) {
    this.waiting = null;
    this.progress = new Progress(recording);
    this.fitted = false;
    document.body.classList.add("has-run");
    this.player.open(recording, options);
    this.#head();
    this.#button();
  }

  #button() {
    const button = $("#run");
    const busy = Boolean(this.running);
    button.classList.toggle("stop", busy);
    button.classList.toggle("strong", !busy);
    button.firstElementChild.textContent = busy ? "Stop the experiment" : "Run the experiment";
  }

  #head() {
    const { recording, speed: rate, playing, time } = this.player;
    if (!recording) return;
    const { brief, plan, running } = recording;
    $("#run-title").textContent = plan.title || `${brief.method} on ${plan.profile.name.toLowerCase()}`;
    $("#run-sub").textContent = `${plan.title ? `${brief.method}. ` : ""}${linkText(plan.profile)} Seed ${plan.seed}.`;
    const badge = $("#badge");
    const live = running && playing && recording.last - time < 0.25;
    const at = rate === 1 ? "" : `, shown at ${$("#speed").selectedOptions[0].textContent}`;
    badge.className = `badge${running ? " live" : ""}`;
    badge.textContent = live ? "Live" : running ? `Running now${at}` : brief.recorded ? "Replay of a saved run" : "Replay";
    badge.hidden = false;
  }

  // -- playing ------------------------------------------------------------------------

  #setUpPlayer() {
    const { player } = this;
    const scrub = $("#scrub");
    $("#play").addEventListener("click", () => player.toggle());
    $("#restart").addEventListener("click", () => { player.seek(0); player.toggle(true); });
    $("#step-back").addEventListener("click", () => player.step(-1));
    $("#step-next").addEventListener("click", () => player.step(1));
    $("#zoom-in").addEventListener("click", () => this.stage.zoom(0.7));
    $("#zoom-out").addEventListener("click", () => this.stage.zoom(1 / 0.7));
    $("#speed").addEventListener("change", (event) => { player.speed = Number(event.target.value); this.#head(); });
    scrub.addEventListener("input", () => player.seek((scrub.value / 1000) * player.end));
    player.addEventListener("state", () => {
      const button = $("#play");
      button.replaceChildren(icon(player.playing ? "pause" : player.ended ? "start" : "play"));
      button.setAttribute("aria-label", player.playing ? "Pause" : player.ended ? "Play again" : "Play");
      this.#head();
    });
    document.addEventListener("keydown", (event) => {
      const { target, key } = event;
      if ($("#view-lab").hidden || document.querySelector("dialog[open]") || /INPUT|SELECT|TEXTAREA/.test(target.tagName)) return;
      if (key === " " && target.tagName !== "BUTTON") { event.preventDefault(); player.toggle(); }
      if (target.getAttribute?.("role") === "tab") return;
      if (key === "ArrowRight") player.step(1);
      if (key === "ArrowLeft") player.step(-1);
    });
  }

  setSpeed(value) {
    this.player.speed = value;
    $("#speed").value = String(value);
  }

  async inspect(packet) {
    if (!packet.inspect) {
      toast("This is a part of a TCP stream. Its headers stay inside the operating system.");
      return;
    }
    const { recording } = this.player;
    this.player.toggle(false);
    const [title, text] = describe(packet, recording);
    const way = packet.dir === "up" ? "From the client to the server" : "From the server to the client";
    const detail = await attempt(get)(`runs/${recording.id}/packets/${packet.event}`);
    if (detail) showPacket(detail, title, `${text}. ${way}, at ${(packet.t * 1000).toFixed(1)} ms.`);
  }

  // -- drawing ---------------------------------------------------------------------------

  #draw(frame) {
    const { player, progress } = this;
    const { recording } = player;
    for (const control of $("#transport").children) control.inert = !recording && control.id !== "speed";
    if (recording && !this.fitted && recording.packets.length > 3) { this.stage.fit(); this.fitted = true; }
    progress?.seek(player.time);
    this.stage.draw();
    if (!recording) return;
    const { end, time } = player;
    const part = end ? time / end : 0;
    const scrub = $("#scrub");
    scrub.value = part * 1000;
    scrub.style.setProperty("--at", `${part * 100}%`);
    this.#picture();
    if (frame % 6) return;
    $("#clock").replaceChildren(`${time.toFixed(3)} s `, el("small", {}, `of ${end.toFixed(2)} s`));
    this.#panels();
    this.#charts();
    this.#marks();
    if (recording.running) this.#head();
    this.log.draw();
  }

  /** Draw the bytes that have arrived. The sample file is an uncompressed bitmap. */
  #picture() {
    const { progress, player: { recording } } = this;
    const canvas = $("#picture");
    canvas.hidden = recording.plan.file !== this.state.picture;
    if (canvas.hidden) return;
    const context = canvas.getContext("2d");
    if (this.pictureOf !== progress || this.pictureVersion !== progress.version) {
      this.pictureOf = progress;
      this.pictureVersion = progress.version;
      this.drawn = { data: new Uint8Array(54 + 240 * 150 * 3), at: 0, used: 0 };
      context.clearRect(0, 0, canvas.width, canvas.height);
    }
    const { drawn } = this;
    if (drawn.used === progress.content.length) return;
    const before = drawn.at;
    for (; drawn.used < progress.content.length; drawn.used += 1) {
      const piece = Uint8Array.from(atob(progress.content[drawn.used]), (char) => char.charCodeAt(0));
      drawn.data.set(piece.subarray(0, drawn.data.length - drawn.at), drawn.at);
      drawn.at += piece.length;
    }
    // 54 bytes of header, then blue, green and red of each pixel from the top down.
    const first = Math.max(0, Math.floor((before - 54) / 720));
    const last = Math.min(150, Math.ceil((drawn.at - 54) / 720));
    if (last <= first) return;
    const image = context.createImageData(240, last - first);
    for (let pixel = 0; pixel < (last - first) * 240; pixel += 1) {
      const from = 54 + (first * 240 + pixel) * 3;
      if (from + 3 > drawn.at) break;
      image.data.set([drawn.data[from + 2], drawn.data[from + 1], drawn.data[from], 255], pixel * 4);
    }
    context.putImageData(image, 0, first);
  }

  #panels() {
    const { progress, player: { recording, time } } = this;
    const { brief, plan } = recording;
    const { summary } = brief;
    $("#file-name").textContent = plan.file === this.state.picture ? "The picture so far" : plan.file;
    $("#sender-state").textContent = progress.sender;
    $("#receiver-state").textContent = progress.receiver;
    this.#pieces();

    const over = !recording.running && time >= recording.end;
    this.#verdict(over, brief);
    const rows = over && brief.status === "done"
      ? [["Time", `${summary.seconds.toFixed(2)} s`], ["Speed of the file", speed(summary.goodput_kbps)], ["Everything on the wire", speed(summary.throughput_kbps)]]
      : [["Received", bytes(progress.received)], ["Speed so far", speed((progress.received * 8) / (time || 1) / 1000)]];
    if (plan.protocol === "rudp") {
      const { count: n } = progress;
      rows.push(["Pieces sent", count(n.sent)], ["Sent again", count(n.again)], ["Timeouts", count(n.timeouts)], ["Lost on the link", count(n.lost)], ["Duplicates ignored", count(n.duplicates)]);
      const last = progress.rtt.at(-1);
      if (last) rows.push(["Round trip", ms(over ? summary.rtt_ms : last[1])]);
      if (over && summary.window_limit_kbps) rows.push(["Limit in theory", speed(summary.window_limit_kbps), "theory"]);
    }
    $("#numbers-title").textContent = over ? "Result" : "So far";
    $("#numbers").replaceChildren(...rows.map(([name, value, kind]) => el("div", { class: kind }, el("dt", {}, name), el("dd", {}, value))));
  }

  #verdict(over, brief) {
    const box = $("#verdict");
    box.hidden = !over;
    if (!over) { this.verdictOf = null; return; }
    if (this.verdictOf === brief) return;
    this.verdictOf = brief;
    const good = brief.status === "done";
    box.classList.toggle("bad", !good);
    const title = good ? "Identical to the original" : brief.status === "cancelled" ? "You stopped the transfer" : "The transfer failed";
    const text = good
      ? ["SHA-256 ", el("code", {}, brief.summary.sha256.slice(0, 24)), "…"]
      : [`${sentence(brief.error)} No partial file was kept.`];
    box.replaceChildren(icon(good ? "ok" : "bad"), el("span", {}, el("b", {}, title), ...text));
  }

  #pieces() {
    const { progress, player: { recording } } = this;
    const http = recording.plan.protocol === "http";
    const total = recording.pieces;
    const [context, width, height] = fresh($("#pieces"));
    const complete = recording.size > 0 && progress.received === recording.size;
    const inOrder = http ? Math.floor(progress.received / recording.chunk) + (complete ? 1 : 0) : 0;
    const colors = {
      [PIECE.none]: color("raise"), [PIECE.sent]: color("data"), [PIECE.lost]: color("loss"),
      [PIECE.held]: color("ack"), [PIECE.done]: color("good"),
    };
    let size = 14; // the largest square with which all of them fit
    while (size > 2 && Math.ceil(total / Math.floor(width / size)) * size > height) size -= 0.5;
    const across = Math.floor(width / size);
    const gap = size > 5 ? 2 : 0.5;
    let done = 0;
    for (let i = 0; i < total; i += 1) {
      const state = i < inOrder ? PIECE.done : progress.pieces.get(i) ?? PIECE.none;
      if (state === PIECE.done) done += 1;
      context.fillStyle = colors[state];
      context.fillRect((i % across) * size, Math.floor(i / across) * size, size - gap, size - gap);
    }
    const unit = http ? "parts of 1,200 bytes" : "pieces";
    const early = progress.held ? `, ${progress.held} waiting` : "";
    $("#pieces-text").textContent = total ? `${count(done)} of ${count(total)} ${unit} in place${early}` : "";
  }

  #charts() {
    const { progress, player } = this;
    const { recording, time } = player;
    const xMax = Math.max(recording.end, 0.001);
    const x = (value, exact) => {
      if (exact) return `${value.toFixed(3)} s`;
      return xMax < 0.5 ? `${Math.round(value * 1000)} ms` : `${Number(value.toFixed(2))} s`;
    };
    const onPick = (value) => player.seek(value);
    const rudp = recording.plan.protocol === "rudp";
    $("#rtt-key").hidden = !rudp;
    if (rudp) {
      lineChart($("#chart-rtt"), {
        series: [
          { name: "Timeout", color: color(this.stage.light ? "data" : "strong"), kind: "step", points: progress.rtt.map(([t, , rto]) => [t, rto]) },
          { name: "Round trip", color: color("ack"), kind: "dots", points: progress.rtt.map(([t, sample]) => [t, sample]) },
        ],
        xMax, now: time, x, onPick,
        y: (value, exact) => (exact ? ms(value) : `${Math.round(value)} ms`),
        empty: "No round trip has been measured yet",
      });
    } else {
      $("#chart-rtt").replaceChildren(el("p", { class: "empty-text" }, "TCP measures this inside the operating system"));
    }
    const kilobytes = recording.size / 1024;
    const limit = recording.brief.summary?.window_limit_kbps; // kbit/s
    const perSecond = limit ? (limit * 1000) / 8 / 1024 : 0;
    const full = perSecond ? Math.min(xMax, kilobytes / perSecond) : 0;
    lineChart($("#chart-bytes"), {
      series: [{
        name: "In order", color: color("good"), kind: "step", wash: true,
        points: [...progress.delivered, [time, progress.received]].map(([t, n]) => [t, n / 1024]),
      }],
      refs: limit ? [{ name: "Limit in theory", points: [[0, 0], [full, full * perSecond]] }] : [],
      xMax, yMax: kilobytes || 1, now: time, x, onPick,
      y: (value) => `${Math.round(value)} KB`,
      empty: "Nothing has arrived yet",
    });
    $("#limit-key").hidden = !limit;
  }

  #marks() {
    const { recording, end } = this.player;
    const [context, width, height] = fresh($("#scrub-marks"));
    const colors = { loss: color("loss"), timeout: color("soft") };
    for (const { t, kind } of recording.troubles) {
      const x = 8 + (t / (end || 1)) * (width - 16);
      context.fillStyle = colors[kind];
      context.fillRect(x - 0.75, kind === "loss" ? 1 : height - 8, 1.5, 7);
    }
  }
}

/** A cleared canvas at the resolution of the screen. */
function fresh(canvas) {
  const ratio = window.devicePixelRatio || 1;
  const [width, height] = [canvas.clientWidth, canvas.clientHeight];
  canvas.width = width * ratio;
  canvas.height = height * ratio;
  const context = canvas.getContext("2d");
  context.scale(ratio, ratio);
  return [context, width, height];
}

const capital = (text) => text[0].toUpperCase() + text.slice(1);
export const sentence = (text) => `${capital(text || "unknown error").replace(/\.$/, "")}.`;

export function linkText(profile) {
  const parts = [];
  const percent = (value) => `${Math.round(value * 100)}%`;
  if (profile.latency_ms) parts.push(`${profile.latency_ms} ms each way`);
  if (profile.loss) parts.push(`${percent(profile.loss)} of packets lost`);
  if (profile.ack_loss) parts.push(`${percent(profile.ack_loss)} of receipts lost`);
  if (profile.duplicate) parts.push(`${percent(profile.duplicate)} sent twice`);
  if (profile.reorder) parts.push(`${percent(profile.reorder)} overtaken`);
  if (profile.bandwidth_kbps) parts.push(speed(profile.bandwidth_kbps).replace(".00", ""));
  if (profile.outage_after) parts.push(profile.outage_ms ? `down for ${profile.outage_ms} ms` : "goes down for good");
  if (profile.rules?.length) parts.push(`${profile.rules.length} chosen faults`);
  return `${parts.length ? capital(parts.join(", ")) : "No delay and no loss"}.`;
}

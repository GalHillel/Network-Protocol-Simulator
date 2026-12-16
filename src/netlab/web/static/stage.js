// The wire. At the bottom, the two computers and the packets between them now.
// Above it, what already happened moves up like paper out of a chart recorder:
// every packet leaves a line from where and when it was sent to where and when it
// arrived.

import { $, color, ms } from "./dom.js";

const LANE = 108;
const NAMES = { OPEN: "Request", ACCEPT: "Offer", FIN: "End", FINACK: "Checked", RESET: "Stop", STREAM: "" };

export class Stage {
  constructor(player, progress, onSelect) {
    this.player = player;
    this.progress = progress; // a function: the progress of the open recording
    this.canvas = $("#stage");
    this.tip = $("#tip");
    this.context = this.canvas.getContext("2d");
    this.lines = [];
    this.hover = null;
    this.span = 0.25;
    this.readColors();
    new ResizeObserver(() => this.#resize()).observe(this.canvas);
    this.canvas.addEventListener("pointermove", (event) => this.#point(event));
    this.canvas.addEventListener("pointerleave", () => { this.hover = null; this.tip.hidden = true; });
    this.canvas.addEventListener("click", () => { if (this.hover) onSelect(this.hover); });
    this.canvas.addEventListener("wheel", (event) => {
      if (!player.recording) return;
      event.preventDefault();
      this.zoom(event.deltaY > 0 ? 1.15 : 1 / 1.15);
    }, { passive: false });
  }

  readColors() {
    this.colors = Object.fromEntries(
      ["data", "ack", "ctrl", "loss", "good", "ink", "soft", "line", "panel", "raise", "paper", "night", "strong"].map((name) => [name, color(name)]),
    );
    this.light = document.documentElement.dataset.theme === "light";
  }

  zoom(factor) { this.span = Math.max(0.01, Math.min(this.span * factor, 30)); }

  fit() {
    const { recording } = this.player;
    if (!recording) return;
    const { loss, ack_loss, burst, outage_after, rules } = recording.plan.profile;
    // After a loss nothing moves for a while. Show enough time to keep the loss in view.
    const least = loss || ack_loss || burst || outage_after || rules.length ? 0.26 : 0.03;
    this.span = Math.max(least, Math.min(recording.roundTrip() * 7, 4));
  }

  #resize() {
    const ratio = window.devicePixelRatio || 1;
    this.width = this.canvas.clientWidth;
    this.height = this.canvas.clientHeight;
    this.canvas.width = Math.round(this.width * ratio);
    this.canvas.height = Math.round(this.height * ratio);
    this.context.setTransform(ratio, 0, 0, ratio, 0, 0);
  }

  draw() {
    const { context: c, colors, width, height } = this;
    if (!width) return;
    c.clearRect(0, 0, width, height);
    this.lines = [];
    const { recording, time } = this.player;
    this.narrow = width < 620;
    this.left = this.narrow ? 62 : Math.max(152, width * 0.18);
    this.right = width - (this.narrow ? 62 : Math.max(150, width * 0.18));
    this.now = height - LANE;
    this.scale = this.now / this.span;
    if (!recording) return;

    c.fillStyle = colors.panel;
    c.fillRect(this.left, 0, this.right - this.left, this.now);
    this.#grid(time);
    c.strokeStyle = colors.line;
    c.lineWidth = 2;
    for (const x of [this.left, this.right]) this.#segment(x, 0, x, this.now + 22);

    const { packets } = recording;
    const moving = [];
    const end = lowerBound(packets, time + 1e-9);
    for (let i = lowerBound(packets, time - this.span - 12); i < end; i += 1) this.#packet(recording, packets[i], time, moving);
    const labels = { up: -99, down: -99 };
    for (let i = this.lines.length - 1; i >= 0; i -= 1) this.#label(this.lines[i], labels);
    this.#marks(recording, time);
    this.#lane(recording, time, moving);
  }

  #y(t, time) { return this.now - (time - t) * this.scale; }

  #grid(time) {
    const { context: c, colors } = this;
    const steps = [0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10];
    const step = steps.find((value) => value * this.scale >= 56) ?? 10;
    c.font = this.#font(11.5, 450);
    c.textAlign = "left";
    for (let t = Math.floor(time / step) * step; t > time - this.span && t >= -1e-9; t -= step) {
      const y = this.#y(t, time);
      c.globalAlpha = 0.55;
      c.strokeStyle = colors.line;
      c.lineWidth = 1;
      this.#segment(this.left, y, this.right, y);
      c.globalAlpha = 1;
      if (!this.narrow && y > 14) {
        c.fillStyle = colors.soft;
        c.fillText(step < 1 ? `${Math.round(t * 1000)} ms` : `${t.toFixed(0)} s`, 8, y + 4);
      }
    }
  }

  #kind(packet) {
    if (packet.type === "DATA" || (packet.type === "STREAM" && packet.dir === "down")) return "data";
    if (packet.type === "ACK") return "ack";
    return "ctrl";
  }

  #packet(recording, packet, time, moving) {
    const { context: c, colors } = this;
    const from = packet.dir === "up" ? this.left : this.right;
    const to = packet.dir === "up" ? this.right : this.left;
    const kind = this.#kind(packet);
    const copies = packet.lost ? 1 : Math.max(packet.copies, 1);
    for (let copy = 0; copy < copies; copy += 1) {
      const whole = packet.lost
        ? Math.max(recording.delay, 4 / this.scale)
        : Math.max(recording.arrival(packet, copy) - packet.t, 1e-6);
      const part = packet.lost ? packet.stop : 1;
      const done = Math.min((time - packet.t) / whole, part);
      const x = from + (to - from) * done;
      const y1 = this.#y(packet.t, time);
      const y2 = this.#y(packet.t + whole * done, time);
      if (y2 < -10) continue;
      this.lines.push({ packet, kind, x1: from, y1, x2: x, y2, copy });
      const on = this.hover === packet;
      c.globalAlpha = on ? 1 : packet.lost ? 0.95 : 0.8;
      c.strokeStyle = packet.lost ? colors.loss : colors[kind];
      c.lineWidth = on ? 4 : kind === "data" ? 2.25 : 1.6;
      // The same receipt number again is normal. Only a repeated piece is a resend.
      c.setLineDash((packet.copy > 1 && kind !== "ack") || copy > 0 ? [7, 4] : []);
      this.#segment(from, y1, x, y2);
      c.setLineDash([]);
      if (packet.lost && done >= part) this.#cross(x, y2, 5.5);
      c.globalAlpha = 1;
      const age = (time - packet.t - whole * part) * this.scale;
      if (done < part) moving.push({ x, kind, packet, alpha: 1 });
      else if (packet.lost && age < 90) moving.push({ x, kind, packet, alpha: 1 - age / 90, dead: true });
    }
  }

  #label({ packet, kind, x1, y1, copy }, labels) {
    if (copy || y1 < 8 || y1 > this.now - 2 || kind === "ack" || Math.abs(y1 - labels[packet.dir]) < 15) return;
    labels[packet.dir] = y1;
    const { context: c, colors } = this;
    const text = NAMES[packet.type] ?? `${packet.index}${packet.copy > 1 ? " again" : ""}`;
    c.font = this.#font(12, 600);
    c.textAlign = packet.dir === "up" ? "left" : "right";
    const x = x1 + (packet.dir === "up" ? 8 : -8);
    c.strokeStyle = colors.panel; // keeps the lines from crossing the text
    c.lineWidth = 5;
    c.lineJoin = "round";
    c.strokeText(text, x, y1 - 5);
    c.fillStyle = packet.lost ? colors.loss : colors.ink;
    c.fillText(text, x, y1 - 5);
  }

  #marks(recording, time) {
    const { context: c, colors } = this;
    const { armed } = this.progress();
    if (armed && time - armed.t > recording.roundTrip() * 1.15) {
      // The sender is still waiting. This bracket grows until its timer ends.
      const top = this.#y(armed.t, time);
      c.strokeStyle = colors.soft;
      c.lineWidth = 2;
      c.beginPath();
      c.moveTo(this.right + 5, top);
      c.lineTo(this.right + 11, top);
      c.lineTo(this.right + 11, this.now);
      c.stroke();
      if (!this.narrow) {
        c.font = this.#font(12, 480);
        c.textAlign = "left";
        c.fillStyle = colors.soft;
        c.fillText(`Waiting for ${armed.index}`, this.right + 17, this.now - 8);
      }
    }
    const last = { client: 99999, server: armed ? this.now - 4 : 99999 };
    for (let i = recording.marks.length - 1; i >= 0; i -= 1) {
      const mark = recording.marks[i];
      if (mark.t > time) continue;
      const y = this.#y(mark.t, time);
      if (y < -20) break;
      const server = mark.side === "server";
      const x = server ? this.right : this.left;
      const out = server ? 1 : -1;
      const bad = mark.kind === "timeout" || mark.kind === "failed";
      const tone = bad ? colors.loss : mark.kind === "verified" ? colors.good : colors.soft;
      c.strokeStyle = tone;
      c.fillStyle = tone;
      c.lineWidth = 2;
      c.beginPath();
      if (mark.kind === "timeout") {
        const top = this.#y(mark.from, time);
        c.moveTo(x + out * 5, top);
        c.lineTo(x + out * 11, top);
        c.lineTo(x + out * 11, y);
        c.lineTo(x + out * 5, y);
        c.stroke();
      } else {
        c.arc(x, y, 4, 0, 7);
        c.fill();
      }
      if (this.narrow || y > this.now - 6 || last[mark.side] - y < 15) continue;
      last[mark.side] = y;
      c.font = this.#font(12, bad ? 600 : 480);
      c.textAlign = server ? "left" : "right";
      c.fillStyle = bad ? colors.loss : colors.soft;
      c.fillText(mark.text, x + out * 17, y + 4);
    }
  }

  #lane(recording, time, moving) {
    const { context: c, colors, left, right, now } = this;
    const y = now + LANE / 2 + 2;
    c.fillStyle = colors.paper;
    c.fillRect(0, now, this.width, LANE);
    c.strokeStyle = colors.soft;
    c.lineWidth = 1.5;
    this.#segment(left, now, right, now);
    c.fillStyle = colors.raise;
    this.#round(left, y - 19, right - left, 38, 19);
    c.fill();

    const crowded = moving.length > 14;
    for (const { x, kind, packet, alpha, dead } of moving) {
      c.globalAlpha = alpha;
      c.strokeStyle = dead ? colors.loss : colors[kind];
      c.lineWidth = 1;
      if (!crowded) this.#segment(x, now, x, y - 10);
      this.#glyph(x, y, kind, packet, crowded, dead);
      c.globalAlpha = 1;
    }
    this.#computer(left, y, "Client", false);
    this.#computer(right, y, "Server", true);
    if (recording.plan.protocol === "rudp") this.#timer(right, y, time, this.progress().armed);
  }

  #glyph(x, y, kind, packet, small, dead) {
    const { context: c, colors } = this;
    c.fillStyle = dead ? colors.paper : colors[kind];
    c.strokeStyle = dead ? colors.loss : colors.raise;
    c.lineWidth = 2;
    if (kind === "data") {
      const [w, h] = small ? [17, 15] : [34, 23];
      this.#round(x - w / 2, y - h / 2, w, h, 3);
    } else if (kind === "ack") {
      c.beginPath();
      c.arc(x, y, small ? 6 : 11, 0, 7);
    } else {
      const r = small ? 7 : 11;
      c.beginPath();
      c.moveTo(x, y - r);
      c.lineTo(x + r, y);
      c.lineTo(x, y + r);
      c.lineTo(x - r, y);
      c.closePath();
    }
    c.fill();
    c.stroke();
    if (dead) { this.#cross(x, y, 5); return; }
    if (small || kind === "ctrl" || packet.type === "STREAM") return;
    c.fillStyle = kind === "data" && !this.light ? "#1d1503" : "#fff";
    c.font = this.#font(kind === "data" ? 13 : 11, 680);
    c.textAlign = "center";
    c.fillText(String(packet.index), x, y + 4.5);
    if (packet.copy > 1 && kind === "data" && x - this.left > 70 && this.right - x > 70) {
      c.fillStyle = colors.ink;
      c.font = this.#font(11, 560);
      c.fillText(`copy ${packet.copy}`, x, y + 32);
    }
  }

  #computer(x, y, name, server) {
    const { context: c, colors } = this;
    c.fillStyle = colors.night;
    c.strokeStyle = colors.soft;
    c.lineWidth = 2;
    if (server) {
      for (const top of [-25, -7, 11]) {
        this.#round(x - 23, y + top, 46, 15, 3);
        c.fill();
        c.stroke();
        c.fillStyle = colors.good;
        c.beginPath();
        c.arc(x - 14, y + top + 7.5, 2.2, 0, 7);
        c.fill();
        c.fillStyle = colors.night;
      }
    } else {
      this.#round(x - 23, y - 23, 46, 32, 4);
      c.fill();
      c.stroke();
      c.beginPath();
      c.moveTo(x - 30, y + 16);
      c.lineTo(x + 30, y + 16);
      c.lineTo(x + 24, y + 23);
      c.lineTo(x - 24, y + 23);
      c.closePath();
      c.fill();
      c.stroke();
    }
    c.fillStyle = colors.ink;
    c.font = this.#font(13, 620);
    c.textAlign = "center";
    c.fillText(name, x, y + 43);
  }

  #timer(x, y, time, armed) {
    if (!armed) return;
    const { context: c, colors } = this;
    const left = armed.t + armed.rto - time;
    const part = Math.max(0, Math.min(left / armed.rto, 1));
    const at = x + (this.narrow ? 42 : 46);
    c.lineWidth = 4;
    c.strokeStyle = colors.line;
    c.beginPath();
    c.arc(at, y - 2, 11, 0, 7);
    c.stroke();
    c.strokeStyle = part < 0.35 ? colors.loss : this.light ? colors.data : colors.strong;
    c.beginPath();
    c.arc(at, y - 2, 11, -Math.PI / 2, -Math.PI / 2 + part * Math.PI * 2);
    c.stroke();
    if (this.narrow) return;
    c.textAlign = "left";
    c.fillStyle = colors.ink;
    c.font = this.#font(13, 620);
    c.fillText(ms(Math.max(left, 0) * 1000), at + 19, y - 3);
    c.fillStyle = colors.soft;
    c.font = this.#font(11.5, 450);
    c.fillText("until resend", at + 19, y + 12);
  }

  // -- pointing ----------------------------------------------------------------

  #point(event) {
    const box = this.canvas.getBoundingClientRect();
    const [x, y] = [event.clientX - box.left, event.clientY - box.top];
    let best = 9;
    this.hover = null;
    for (const line of this.lines) {
      const gap = distance(x, y, line);
      if (gap < best) { best = gap; this.hover = line.packet; }
    }
    this.canvas.style.cursor = this.hover?.inspect ? "pointer" : "crosshair";
    this.tip.hidden = !this.hover;
    if (!this.hover) return;
    const [title, text] = describe(this.hover, this.player.recording);
    this.tip.replaceChildren(Object.assign(document.createElement("b"), { textContent: title }), text);
    const { offsetWidth: w, offsetHeight: h } = this.tip;
    this.tip.style.left = `${Math.min(x + 14, this.width - w - 8)}px`;
    this.tip.style.top = `${y + 18 + h > this.height ? y - h - 10 : y + 18}px`;
  }

  // -- drawing helpers -----------------------------------------------------------

  #font(size, weight) { return `${weight} ${size}px Archivo, sans-serif`; }

  #segment(x1, y1, x2, y2) {
    const { context: c } = this;
    c.beginPath();
    c.moveTo(x1, y1);
    c.lineTo(x2, y2);
    c.stroke();
  }

  #cross(x, y, r) {
    this.context.strokeStyle = this.colors.loss;
    this.context.lineWidth = 3;
    this.#segment(x - r, y - r, x + r, y + r);
    this.#segment(x + r, y - r, x - r, y + r);
  }

  #round(x, y, w, h, r) {
    this.context.beginPath();
    this.context.roundRect(x, y, w, h, r);
  }
}

const CAUSES = {
  loss: "Lost at random",
  burst: "Lost in a burst",
  queue: "Lost because the queue was full",
  outage: "Lost because the link was down",
  rule: "Lost on purpose by this experiment",
};

export function describe(packet, recording) {
  const size = `${packet.size.toLocaleString("en-US")} bytes`;
  const names = {
    DATA: `Piece ${packet.index}`,
    ACK: `Receipt: ready for piece ${packet.index}`,
    OPEN: "Request for the file",
    ACCEPT: "The server's offer",
    FIN: "End of the file, with its hash",
    FINACK: "The hash was checked",
    RESET: "The session was ended",
    STREAM: `${size} of the TCP stream`,
  };
  const again = packet.copy > 1 ? (packet.type === "ACK" ? ", repeated" : `, copy ${packet.copy}`) : "";
  const title = `${names[packet.type] ?? packet.type}${again}`;
  if (packet.lost) return [title, `${CAUSES[packet.cause] ?? "Lost"}, ${size}`];
  const took = ms((recording.arrival(packet) - packet.t) * 1000);
  const extra = packet.held_back ? ". Held back by the link" : packet.copies > 1 ? ". Delivered twice by the link" : "";
  return [title, `${size}, crossed in ${took}${extra}`];
}

function distance(x, y, { x1, y1, x2, y2 }) {
  const [dx, dy] = [x2 - x1, y2 - y1];
  const part = Math.max(0, Math.min(1, ((x - x1) * dx + (y - y1) * dy) / (dx * dx + dy * dy || 1)));
  return Math.hypot(x - x1 - part * dx, y - y1 - part * dy);
}

/** The first place in a list ordered by time that is not before `t`. */
export function lowerBound(list, t) {
  let low = 0;
  let high = list.length;
  while (low < high) {
    const middle = (low + high) >> 1;
    if (list[middle].t < t) low = middle + 1; else high = middle;
  }
  return low;
}

// Every event of a run as a list. Only the visible rows are in the page, so a run
// with fifty thousand events scrolls as easily as one with fifty.

import { $, $$, count, el } from "./dom.js";
import { lowerBound } from "./stage.js";

const ROW = 28;
const TITLES = {
  send_open: "Request file", open: "Session opened", state: "State", packet: "Crosses the link", drop: "Lost", deliver: "Delivered",
  send_data: "Send piece", send_ack: "Send receipt", rtt: "Round trip", timeout: "Timeout", duplicate: "Duplicate", held: "Kept for later",
  verified: "Hash verified", send_fin: "Send end", send_finack: "Confirm hash", complete: "Complete", closed: "Session closed", failed: "Failed",
  receive: "Read from stream", request: "Request", response: "Response", connected: "Connected", ack_ignored: "Old receipt", rejected: "Rejected",
  refused: "Refused", outside_window: "Outside window",
};
const TROUBLE = new Set(["drop", "timeout", "duplicate", "failed", "rejected", "refused"]);
const HIDDEN = new Set(["session", "packet", "copies", "seq", "payload", "duplicate"]);

const title = (event) => TITLES[event.kind] ?? event.kind;
const trouble = (event) => TROUBLE.has(event.kind) || (event.kind === "send_data" && event.data.cause !== "new");
const details = ({ data }) => Object.entries(data)
  .filter(([key, value]) => !HIDDEN.has(key) && value !== null && value !== "" && value !== false)
  .map(([key, value]) => `${key.replaceAll("_", " ")} ${value}`).join(", ");

export class EventLog {
  constructor(player, onPacket) {
    this.player = player;
    this.onPacket = onPacket;
    this.rows = [];
    this.body = $("#log-body");
    this.space = $("#log-space");
    this.fields = [$("#log-search"), $("#log-source"), $("#log-kind")];
    for (const field of this.fields) field.addEventListener("input", () => { this.key = ""; this.body.scrollTop = 0; this.draw(); });
    this.body.addEventListener("scroll", () => this.draw());
    this.#tabs();
  }

  #tabs() {
    const tabs = $$(".tabs button");
    const choose = (tab) => {
      for (const other of tabs) {
        const on = other === tab;
        other.setAttribute("aria-selected", on);
        other.tabIndex = on ? 0 : -1;
        $(`#${other.getAttribute("aria-controls")}`).hidden = !on;
      }
      this.draw();
    };
    for (const tab of tabs) {
      tab.addEventListener("click", () => choose(tab));
      tab.addEventListener("keydown", (event) => {
        if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
        const other = tabs.find((item) => item !== tab);
        choose(other);
        other.focus();
      });
    }
  }

  #select(recording) {
    const [search, source, kind] = this.fields.map((field) => field.value);
    const words = search.toLowerCase().split(/\s+/).filter(Boolean);
    const key = [recording.id, recording.events.length, search, source, kind].join("|");
    this.searching = words.length > 0;
    if (key === this.key) return;
    this.key = key;
    this.rows = recording.events.filter((event) => event.source !== "lab"
      && (!source || event.source === source)
      && (!kind || trouble(event))
      && words.every((word) => `${event.source} ${title(event)} ${details(event)}`.toLowerCase().includes(word)));
    this.space.style.height = `${this.rows.length * ROW}px`;
    $("#log-count").textContent = `${count(this.rows.length)} event${this.rows.length === 1 ? "" : "s"}`;
  }

  draw() {
    if ($("#log").hidden) return;
    const { recording, time, playing } = this.player;
    if (!recording) { this.space.replaceChildren(el("p", { class: "nothing" }, "Run an experiment to see its events.")); return; }
    this.#select(recording);
    if (!this.rows.length) { this.space.replaceChildren(el("p", { class: "nothing" }, "No event matches this search.")); return; }
    const { body } = this;
    if (playing && !this.searching) body.scrollTop = Math.max(0, lowerBound(this.rows, time) * ROW - body.clientHeight * 0.7);
    const first = Math.max(0, Math.floor(body.scrollTop / ROW) - 4);
    const shown = this.rows.slice(first, first + Math.ceil(body.clientHeight / ROW) + 8);
    this.space.replaceChildren(...shown.map((event, i) => this.#row(event, first + i, recording, time)));
  }

  #row(event, place, recording, time) {
    const names = ["log-row", event.t > time && "future", trouble(event) && "trouble"].filter(Boolean).join(" ");
    const row = el("button", { class: names, type: "button" },
      el("span", {}, `${(event.t * 1000).toFixed(1)} ms`),
      el("span", {}, event.source[0].toUpperCase() + event.source.slice(1)),
      el("span", {}, title(event)),
      el("span", {}, details(event)));
    row.style.top = `${place * ROW}px`;
    row.addEventListener("click", () => {
      this.player.toggle(false);
      this.player.seek(event.t);
      const packet = event.packet && recording.packets.find((item) => item.event === event.id);
      if (packet) this.onPacket(packet);
    });
    return row;
  }
}

// DNS and DHCP: real servers, asked by real clients.

import { $, attempt, el, svg, toast } from "./dom.js";
import { get, post } from "./api.js";
import { showPacket } from "./packet.js";

const ROW = 36;
const KEEP = 60;

export class ServicesView {
  constructor(state) {
    this.client = 0;
    this.dns = new Ladder($("#dns-ladder"), ["Client", "Forwarder", "Zone server"], "Look up a name to see the messages.");
    this.dhcp = new Ladder($("#dhcp-ladder"), ["Client", "DHCP server"], "Connect a client to see the four messages.");
    const select = $("#service-profile");
    for (const [key, profile] of Object.entries(state.profiles)) {
      if (key !== "outage" && key !== "blackout") select.append(el("option", { value: key }, profile.name));
    }
    select.addEventListener("change", attempt(async () => this.show(await post("services/profile", { profile: select.value }))));
    $("#dns-form").addEventListener("submit", attempt(async (event) => {
      event.preventDefault();
      const fields = event.target.elements;
      await this.#lookUp(fields.name.value.trim(), fields.type.value);
    }));
    $("#dhcp-join").addEventListener("click", attempt(async () => {
      this.client = (this.client % 99) + 1;
      await this.#dhcp("acquire", this.client);
    }));
    this.show(state);
    get("services/events").then((events) => { for (const event of events) this.event(event, false); });
    setInterval(() => { if (!$("#view-services").hidden) this.refresh(); }, 1000);
  }

  async refresh() {
    try { this.show(await get("services")); } catch { /* the header already says that the lab is gone */ }
  }

  async #lookUp(name, type) {
    const started = performance.now();
    const answer = await post("dns", { name, type });
    const took = Math.round(performance.now() - started);
    const bold = (text) => el("b", {}, text);
    let text;
    if (!answer.ok) text = [bold("No answer"), `: ${answer.error}.`];
    else if (answer.rcode === "NXDOMAIN") text = [bold("No such name"), `. The zone says that ${name} does not exist, and that is cached too.`];
    else if (answer.rcode === "REFUSED") text = [bold("Refused"), ". The lab only knows names under lab.test."];
    else if (answer.rcode !== "NOERROR") text = [bold(answer.rcode), ". The forwarder got no answer from the zone server."];
    else if (!answer.answers.length) text = [bold("No such record"), `. The name exists, but it has no ${type} record.`];
    else text = [bold(answer.answers.map((record) => record.data).join(", ")), ` in ${took} ms. Keep it for ${Math.min(...answer.answers.map((record) => record.ttl))} s.`];
    $("#dns-result").replaceChildren(...text);
    await this.refresh();
  }

  async #dhcp(action, client) {
    const answer = await post("dhcp", { action, client });
    const result = $("#dhcp-result");
    if (!answer.ok) result.replaceChildren(el("b", {}, `Client ${client} has no address`), `: ${answer.error}.`);
    else if (action === "release") result.textContent = `Client ${client} gave its address back.`;
    else result.replaceChildren(`Client ${client} ${action === "renew" ? "extended" : "received"} `, el("b", {}, answer.address), ".");
    await this.refresh();
  }

  /** Draw the state of the servers. */
  show(state) {
    this.#switches(state.services);
    const names = [...new Set(state.zone.map((record) => record.name)), "missing.lab.test"];
    if ($("#dns-names").children.length !== names.length) $("#dns-names").replaceChildren(...names.map((value) => el("option", { value })));

    const asked = state.cache_hits + state.cache_misses;
    $("#cache-score").textContent = asked ? `${state.cache_hits} of ${asked} questions answered from it` : "";
    table($("#cache"), ["Name", "Type", "Answer", "Forget in"], state.cache.map((entry) => [
      entry.name, entry.type,
      entry.data.join(", ") || (entry.rcode === "NXDOMAIN" ? "No such name" : "No such record"),
      remaining(entry.left, entry.ttl),
    ]), "Empty. Answers stay here until their time runs out.");

    const bound = state.leases.filter((lease) => lease.state === "bound").length;
    $("#pool").textContent = `${bound} of ${state.pool_size} addresses in use`;
    table($("#leases"), ["Address", "Client", "Ends in", ""], state.leases.map((lease) => this.#lease(lease, state)), "No client has an address.");
  }

  #switches(services) {
    const list = $("#service-list");
    const key = JSON.stringify(services);
    if (key === this.servicesKey) return; // keep the focus while nothing changes
    this.servicesKey = key;
    const focused = document.activeElement?.getAttribute("aria-label");
    list.replaceChildren(...services.map(({ name, title, running, port }) => {
      const toggle = el("button", { class: "switch", type: "button", role: "switch", "aria-checked": String(running), "aria-label": title });
      toggle.addEventListener("click", attempt(async () => {
        this.show(await post(`services/${name}/${running ? "stop" : "start"}`));
        toast(`The ${title} is ${running ? "stopped" : "running"}`);
      }));
      return el("li", {}, el("div", {}, el("b", {}, title), el("small", {}, running ? `127.0.0.1:${port}` : "Stopped")), toggle);
    }));
    if (focused) list.querySelector(`[aria-label="${CSS.escape(focused)}"]`)?.focus();
  }

  #lease(lease, state) {
    const bound = lease.state === "bound";
    const client = Number.parseInt(lease.mac.slice(-2), 16);
    const button = (action, text) => {
      const node = el("button", { class: "button small", type: "button" }, text);
      node.addEventListener("click", attempt(() => this.#dhcp(action, client)));
      return node;
    };
    const actions = bound ? el("div", { class: "actions row" }, button("renew", "Renew"), button("release", "Release")) : "Offered";
    return [lease.address, el("span", {}, `Client ${client}`, el("small", {}, lease.mac)), remaining(Math.ceil(lease.left), bound ? state.lease_time : 10), actions];
  }

  event(event, fresh = true) {
    if (event.proto === "dns") this.#dnsEvent(event, fresh);
    else if (event.proto === "dhcp") this.#dhcpEvent(event, fresh);
  }

  #dnsEvent(event, fresh) {
    const { dns } = this;
    const { source, kind, data } = event;
    const question = `${data.type} of ${data.name}?`;
    if (kind === "ask") dns.arrow(event, 0, 1, question, fresh);
    else if (kind === "forward") dns.arrow(event, 1, 2, question, fresh);
    else if (kind === "answer" && source === "upstream") dns.arrow(event, 2, 1, answerText(data), fresh);
    else if (kind === "answer") dns.arrow(event, 1, 0, answerText(data), fresh);
    else if (kind === "drop") dns.lose(data.dir);
    else if (kind === "cache_hit") dns.note(1, "Found in the cache");
    else if (kind === "cached") dns.note(1, `Cached for ${data.ttl} s`);
    else if (kind === "upstream_timeout") dns.note(1, "The zone server is silent");
  }

  #dhcpEvent(event, fresh) {
    const { dhcp } = this;
    const { source, kind, data } = event;
    if (kind === "send") {
      const name = data.type[0] + data.type.slice(1).toLowerCase();
      const ends = source === "client" ? [0, 1] : [1, 0];
      dhcp.arrow(event, ...ends, data.address ? `${name} ${data.address}` : name, fresh);
    } else if (kind === "drop") dhcp.lose(data.dir);
    else if (kind === "exhausted") dhcp.note(1, "No address is free");
    else if (kind === "bound") dhcp.note(0, `Uses ${data.address} for ${data.lease} s`);
  }
}

function answerText({ rcode, answers }) {
  if (rcode !== "NOERROR") return rcode;
  return answers.length ? answers.map((record) => record.data).join(", ") : "No such record";
}

function remaining(left, total) {
  const part = Math.max(0, Math.min(left / total, 1));
  return el("span", { class: "nowrap" }, el("span", { class: "left" }, el("i", { vars: { "--w": part } })), `${left} s`);
}

function table(box, head, rows, empty) {
  if (!rows.length) { box.replaceChildren(el("p", { class: "nothing" }, empty)); return; }
  box.replaceChildren(el("table", {},
    el("thead", {}, el("tr", {}, ...head.map((name) => el("th", {}, name)))),
    el("tbody", {}, ...rows.map((row) => el("tr", {}, ...row.map((cell) => el("td", {}, cell)))))));
}

/** Messages in the order they were sent. The distance between rows is not time. */
class Ladder {
  constructor(box, actors, empty) {
    this.box = box;
    this.actors = actors;
    this.rows = [];
    box.replaceChildren(el("p", { class: "nothing" }, empty));
    new ResizeObserver(() => this.#draw()).observe(box);
  }

  arrow(event, from, to, text, fresh) { this.#add({ event, from, to, text, fresh, t: event.t }); }

  note(at, text) { this.#add({ at, text }); }

  /** The link lost the last message in this direction. */
  lose(direction) {
    const [from, to] = direction === "up" ? [0, 1] : [1, 0];
    const row = this.rows.findLast((item) => item.from === from && item.to === to);
    if (row) { row.lost = true; this.#later(); }
  }

  #add(row) {
    this.rows.push(row);
    if (this.rows.length > KEEP) this.rows.shift();
    this.#later();
  }

  #later() {
    this.waiting ??= requestAnimationFrame(() => { this.waiting = null; this.#draw(); });
  }

  #x(actor) { return 84 + (actor / (this.actors.length - 1)) * (this.width - 84 - 70); }

  #draw() {
    if (!this.rows.length || !this.box.clientWidth) return;
    this.width = this.box.clientWidth - 12;
    const height = 44 + this.rows.length * ROW + 12;
    const root = svg("svg", { viewBox: `0 0 ${this.width} ${height}`, height, role: "img", "aria-label": "Messages in order" });
    this.actors.forEach((name, i) => root.append(
      label(name, { class: "actor", x: this.#x(i), y: 20, "text-anchor": "middle" }),
      svg("line", { class: "rail", x1: this.#x(i), x2: this.#x(i), y1: 30, y2: height }),
    ));
    let before = null;
    this.rows.forEach((row, i) => {
      const y = 58 + i * ROW;
      if (row.at !== undefined) { root.append(...this.#remark(row, y)); return; }
      const gap = before === null ? "" : row.t - before < 2 ? `+${((row.t - before) * 1000).toFixed(1)} ms` : "Later";
      before = row.t;
      root.append(this.#message(row, y, gap));
      row.fresh = false;
    });
    this.box.replaceChildren(root);
    this.box.scrollTop = this.box.scrollHeight;
  }

  #remark({ at, text }, y) {
    const last = at === this.actors.length - 1;
    const x = this.#x(at);
    return [
      svg("circle", { class: "dot", cx: x, cy: y - 4, r: 4 }),
      label(text, { class: "remark", x: x + (last ? -12 : 12), y, "text-anchor": last ? "end" : "start" }),
    ];
  }

  #message(row, y, gap) {
    const right = row.to > row.from;
    const back = right ? "" : " back";
    const [from, to] = [this.#x(row.from), this.#x(row.to)];
    const middle = (from + to) / 2;
    const end = row.lost ? middle : to + (right ? -9 : 9);
    const tip = row.lost
      ? label("×", { class: "cross", x: end, y: y + 6, "text-anchor": "middle" })
      : svg("path", { class: `head${back}`, d: right ? `M${end + 8} ${y}l-9 -5v10z` : `M${end - 8} ${y}l9 -5v10z` });
    const group = svg("g", { class: row.fresh ? "fresh" : "", role: "button", tabindex: 0 },
      svg("rect", { x: 0, y: y - 22, width: this.width, height: ROW, fill: "transparent" }),
      svg("line", { class: `arrow${back}${row.lost ? " lost" : ""}`, x1: from, x2: end, y1: y, y2: y }),
      tip,
      label(row.lost ? `${row.text} (lost)` : row.text, { x: middle, y: y - 6, "text-anchor": "middle" }),
      label(gap, { class: "when", x: 6, y: y + 3 }));
    const open = attempt(async () => {
      const way = `From the ${this.actors[row.from]} to the ${this.actors[row.to]}`;
      showPacket(await get(`services/packet/${row.event.id}`), row.text, `${way.replace(/Client|Forwarder|Zone/g, (word) => word.toLowerCase())}.`);
    });
    group.addEventListener("click", open);
    group.addEventListener("keydown", (event) => { if (event.key === "Enter") open(); });
    return group;
  }
}

function label(content, attributes) {
  const node = svg("text", attributes);
  node.textContent = content;
  return node;
}

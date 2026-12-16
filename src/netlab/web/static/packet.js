// One packet, byte by byte.

import { $, el } from "./dom.js";

const HEADER = { rudp: 16, dns: 12, dhcp: 240 };
const dialog = $("#packet");
$("#packet-close").addEventListener("click", () => dialog.close());
dialog.addEventListener("click", (event) => { if (event.target === dialog) dialog.close(); });

export function showPacket({ hex, size, fields, error, event }, title, text) {
  $("#packet-title").textContent = title;
  $("#packet-sub").textContent = text;
  const cells = [];
  const view = $("#packet-hex");
  const total = hex.length / 2;
  view.replaceChildren();
  for (let row = 0; row < total; row += 16) {
    view.append(el("i", {}, `${row.toString(16).padStart(4, "0")}  `));
    for (let i = row; i < Math.min(row + 16, total); i += 1) {
      const cell = el("span", { class: i < HEADER[event.proto] ? "head" : "" }, hex.slice(i * 2, i * 2 + 2));
      cells.push(cell);
      view.append(cell, i % 16 === 7 ? "  " : " ");
    }
    view.append("\n");
  }
  const rows = fields.map((field) => {
    const note = field.note ? el("small", {}, field.note) : null;
    const row = el("tr", { tabIndex: 0 }, el("td", {}, field.name), el("td", {}, field.value, note));
    const mark = (on) => {
      row.classList.toggle("on", on);
      for (const cell of cells.slice(field.start, field.start + field.length)) cell.classList.toggle("on", on);
    };
    for (const name of ["pointerenter", "focus"]) row.addEventListener(name, () => mark(true));
    for (const name of ["pointerleave", "blur"]) row.addEventListener(name, () => mark(false));
    return row;
  });
  $("#packet-fields").replaceChildren(el("tbody", {}, ...rows));
  const shown = size > total ? ` The first ${total} are shown.` : "";
  $("#packet-note").textContent = error
    ? `This packet cannot be read: ${error}.`
    : `These are the ${size} bytes of the real datagram.${shown} Point at a field to find it.`;
  dialog.showModal();
  view.scrollTop = 0;
}

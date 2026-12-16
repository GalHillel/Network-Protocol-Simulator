// Small SVG charts. Marks are thin, grids are quiet, and hovering gives the numbers.

import { el, svg } from "./dom.js";

const PAD = { left: 46, right: 12, top: 8, bottom: 20 };

export function ticks(max, target = 4) {
  if (!(max > 0)) return [0];
  const raw = max / target;
  const power = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 5, 10].map((n) => n * power).find((n) => n >= raw);
  const list = [];
  for (let value = 0; value <= max * 1.0001; value += step) list.push(Number(value.toPrecision(12)));
  return list;
}

/**
 * series: [{ name, color, points: [[x, y]], kind: "line" | "step" | "dots", wash }]
 * refs:   [{ name, points: [[x, y], [x, y]] }]
 */
export function lineChart(box, { series, refs = [], xMax, yMax, now, x, y, empty, onPick }) {
  const width = box.clientWidth || 400;
  const height = box.clientHeight || 120;
  const all = series.flatMap((item) => item.points);
  if (!all.length) {
    box.replaceChildren(el("p", { class: "empty-text" }, empty));
    return;
  }
  const top = (yMax ?? Math.max(...all.map((point) => point[1]), ...refs.flatMap((ref) => ref.points.map((p) => p[1])))) * 1.06 || 1;
  const right = xMax || all.at(-1)[0] || 1;
  const px = (value) => PAD.left + (value / right) * (width - PAD.left - PAD.right);
  const py = (value) => height - PAD.bottom - (Math.min(value, top) / top) * (height - PAD.top - PAD.bottom);
  const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, "aria-hidden": "true" });

  for (const value of ticks(top, 3)) {
    root.append(svg("line", { class: "grid", x1: PAD.left, x2: width - PAD.right, y1: py(value), y2: py(value) }));
    const text = svg("text", { x: PAD.left - 8, y: py(value) + 4, "text-anchor": "end" });
    text.textContent = y(value);
    root.append(text);
  }
  const xs = ticks(right, Math.max(2, Math.round(width / 110)));
  for (const value of xs) {
    if (px(value) > width - 18 && value !== 0) continue;
    const text = svg("text", { x: px(value), y: height - 4, "text-anchor": value ? "middle" : "start" });
    text.textContent = x(value);
    root.append(text);
  }
  for (const ref of refs) {
    root.append(svg("path", { class: "ref", d: path(ref.points.map(([a, b]) => [px(a), py(b)])) }));
  }
  for (const item of series) {
    if (!item.points.length) continue;
    const points = item.points.map(([a, b]) => [px(a), py(b)]);
    if (item.kind === "dots") {
      const d = points.map(([a, b]) => `M${a.toFixed(1)} ${b.toFixed(1)}h0`).join("");
      root.append(svg("path", { d, stroke: item.color, "stroke-width": points.length > 150 ? 4 : 6, "stroke-linecap": "round" }));
      continue;
    }
    const d = path(points, item.kind === "step");
    if (item.wash) root.append(svg("path", { class: "wash", fill: item.color, d: `${d}V${py(0)}H${points[0][0]}Z` }));
    root.append(svg("path", { class: "series", stroke: item.color, d }));
  }
  if (now !== undefined && now < right) {
    root.append(svg("line", { class: "now", x1: px(now), x2: px(now), y1: PAD.top, y2: height - PAD.bottom }));
  }

  const cross = svg("line", { class: "now", y1: PAD.top, y2: height - PAD.bottom, visibility: "hidden" });
  root.append(cross);
  const tip = el("div", { class: "tip", hidden: true });
  box.replaceChildren(root, tip);
  const at = (event) => ((event.clientX - root.getBoundingClientRect().left - PAD.left) / (width - PAD.left - PAD.right)) * right;
  root.onpointermove = (event) => {
    const value = Math.max(0, Math.min(at(event), right));
    cross.setAttribute("x1", px(value));
    cross.setAttribute("x2", px(value));
    cross.setAttribute("visibility", "visible");
    tip.replaceChildren(el("b", {}, x(value, true)));
    for (const item of series) {
      const point = before(item.points, value);
      if (point) tip.append(el("span", {}, `${item.name}: ${y(point[1], true)}`), el("br"));
    }
    tip.hidden = false;
    const left = px(value) + 12;
    tip.style.left = `${left + tip.offsetWidth > width ? px(value) - tip.offsetWidth - 12 : left}px`;
    tip.style.top = "4px";
  };
  root.onpointerleave = () => { tip.hidden = true; cross.setAttribute("visibility", "hidden"); };
  if (onPick) root.onclick = (event) => onPick(at(event));
}

function path(points, step = false) {
  return points.map(([a, b], i) => {
    const [x, y] = [a.toFixed(1), b.toFixed(1)];
    return i === 0 ? `M${x} ${y}` : step ? `H${x}V${y}` : `L${x} ${y}`;
  }).join("");
}

function before(points, value) {
  let low = 0;
  let high = points.length;
  while (low < high) {
    const middle = (low + high) >> 1;
    if (points[middle][0] <= value) low = middle + 1; else high = middle;
  }
  return points[low - 1];
}

/** Horizontal bars from one baseline. Rows: { name, value, label, none, color } */
export function bars(rows) {
  const top = Math.max(...rows.map((row) => row.value || 0), 1e-9);
  return el("div", { class: "bars" }, ...rows.map((row) => el("div", {},
    el("div", { class: "name" }, el("span", {}, row.name), el("span", {}, row.label)),
    row.none
      ? el("div", { class: "none" }, row.none)
      : el("div", { class: "track" }, el("i", { vars: { "--w": row.value / top, "--c": row.color } })))));
}

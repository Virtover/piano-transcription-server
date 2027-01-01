// The server panel. Everything shown is built from DOM nodes with
// textContent, never parsed as HTML: job errors, links, and emails come from
// users. Charts are drawn here from what the server already reports; nothing
// is collected for them and nothing is loaded from elsewhere.
"use strict";

const main = document.getElementById("main");
const modalRoot = document.getElementById("modal-root");
const SVG_NS = document.querySelector(".adm-nav svg").namespaceURI;
const REFRESH_SECONDS = 30;
// Changes that need a reason; the server checks this too.
const REASON_REQUIRED = new Set(["job.cancel", "user.credit", "users.credit_all", "users.credit_all_undo", "user.developer", "user.grant", "limits.block"]);
const STATUS_KIND = {
  queued: "info", processing: "busy", completed: "good", failed: "bad",
  cancelled: "quiet", preparing: "quiet", uploading: "quiet",
};
const DURATIONS = [["", "until removed"], ["30m", "30 minutes"], ["1h", "1 hour"], ["6h", "6 hours"], ["1d", "1 day"], ["7d", "7 days"]];
// Icons as path data, drawn with the page's own SVG nodes.
const ICONS = {
  jobs: ["M9 18V5l12-2v13", "M6 21a3 3 0 1 0 0-6 3 3 0 0 0 0 6z", "M18 19a3 3 0 1 0 0-6 3 3 0 0 0 0 6z"],
  users: ["M9 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8z", "M2 21a7 7 0 0 1 14 0", "M16 4a4 4 0 0 1 0 8", "M22 21a7 7 0 0 0-4-6.3"],
  billing: ["M4 20V10", "M10 20V4", "M16 20v-7", "M22 20H2"],
  limits: ["M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18z", "M8 12h8"],
  audit: ["M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z", "M14 3v6h6", "M8 13h8", "M8 17h5"],
  access: ["M6 10h12a2 2 0 0 1 2 2v7a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2v-7a2 2 0 0 1 2-2z", "M8 10V7a4 4 0 0 1 8 0v3"],
  disk: ["M22 12H2", "M5.5 5h13l3.5 7v6a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2v-6z", "M6 16h.01", "M10 16h.01"],
  queue: ["M12 2 2 7l10 5 10-5z", "m2 17 10 5 10-5", "m2 12 10 5 10-5"],
  backup: ["M12 8c4.4 0 8-1.3 8-3s-3.6-3-8-3-8 1.3-8 3 3.6 3 8 3z", "M4 5v14c0 1.7 3.6 3 8 3s8-1.3 8-3V5", "M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3"],
  video: ["M6 5h12a4 4 0 0 1 4 4v6a4 4 0 0 1-4 4H6a4 4 0 0 1-4-4V9a4 4 0 0 1 4-4z", "m10 9 5 3-5 3z"],
  shield: ["M12 3 4 6v6c0 5 3.4 8.3 8 9 4.6-.7 8-4 8-9V6z", "m9 12 2 2 4-4"],
  alert: ["M12 9v4", "M12 17h.01", "M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"],
  info: ["M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20z", "M12 16v-4", "M12 8h.01"],
  search: ["M11 19a8 8 0 1 0 0-16 8 8 0 0 0 0 16z", "m21 21-4.3-4.3"],
  refresh: ["M21 12a9 9 0 1 1-2.6-6.4", "M21 3v6h-6"],
  cloud: ["M17.5 19a4.5 4.5 0 1 0-1.4-8.8A7 7 0 1 0 4 15.5 3.5 3.5 0 0 0 7.5 19z"],
  empty: ["M22 12h-6l-2 3h-4l-2-3H2", "M5.5 5h13l3.5 7v6a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2v-6z"],
  announce: ["M3 11v2a1 1 0 0 0 1 1h2l5 4V6l-5 4H4a1 1 0 0 0-1 1z", "M15 9a3 3 0 0 1 0 6", "M18 6a7 7 0 0 1 0 12"],
  ads: ["M4 5h16a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1z", "m3 16 5-5 4 4 3-3 6 6", "M15.5 9.5h.01"],
};

let me = null;
let currentView = null;
let refreshTimer = null;
let lastStatus = null;

// --- Building blocks -----------------------------------------------------------------

function append(node, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : String(child));
  }
  return node;
}

// Replaces a node's content; empty slots (null, false) are skipped, not shown.
function fill(node, ...children) {
  node.textContent = "";
  return append(node, children);
}

function el(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (name === "text") node.textContent = value;
    else if (name === "class") node.className = value;
    else if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else if (value === true) node.setAttribute(name, "");
    else if (value !== false && value !== null && value !== undefined) node.setAttribute(name, value);
  }
  return append(node, children);
}

function svg(tag, attributes = {}, ...children) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [name, value] of Object.entries(attributes)) {
    if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else if (value !== null && value !== undefined) node.setAttribute(name, value);
  }
  return append(node, children);
}

function icon(name) {
  return svg("svg", { viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": "2", "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true" },
    (ICONS[name] || ICONS.info).map((d) => svg("path", { d })));
}

function iconTile(name, color) {
  return el("div", { class: `ov-icon ${color}` }, icon(name));
}

const numbers = new Intl.NumberFormat("en");

function fmt(value) {
  return value === null || value === undefined ? "–" : numbers.format(value);
}

function compact(value) {
  const size = Math.abs(value);
  if (size >= 1e6) return `${(value / 1e6).toFixed(1).replace(/\.0$/, "")}M`;
  if (size >= 1e3) return `${(value / 1e3).toFixed(1).replace(/\.0$/, "")}K`;
  return String(Math.round(value));
}

function when(timestamp) {
  if (!timestamp) return "–";
  return new Date(timestamp * 1000).toISOString().slice(0, 16).replace("T", " ") + " UTC";
}

function span(seconds) {
  if (seconds === null || seconds === undefined) return "–";
  if (seconds < 60) return `${Math.round(seconds)} s`;
  if (seconds < 3600) return `${Math.round(seconds / 60)} min`;
  if (seconds < 2 * 86400) return `${(seconds / 3600).toFixed(1)} h`;
  return `${Math.round(seconds / 86400)} d`;
}

function ago(timestamp) {
  return timestamp ? `${span(Math.max(0, Date.now() / 1000 - timestamp))} ago` : "–";
}

function bytes(count) {
  if (count === null || count === undefined) return "–";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let index = 0;
  while (count >= 1024 && index < units.length - 1) { count /= 1024; index += 1; }
  return `${count.toFixed(index ? 1 : 0)} ${units[index]}`;
}

function shortId(id) {
  return id ? String(id).slice(0, 8) : "–";
}

function plural(count, one, many) {
  return `${fmt(count)} ${count === 1 ? one : many}`;
}

// --- Talking to the server ---------------------------------------------------------------

async function api(path, options = {}) {
  const response = await fetch(path, {
    credentials: "same-origin",
    headers: options.body ? { "Content-Type": "application/json" } : {},
    ...options,
  });
  let data = null;
  try { data = await response.json(); } catch { data = null; }
  if (!response.ok) {
    const error = new Error(data && typeof data.detail === "string" ? data.detail : `HTTP ${response.status}`);
    error.status = response.status;
    throw error;
  }
  return data;
}

function post(path, body) {
  return api(path, { method: "POST", body: JSON.stringify(body) });
}

function query(parameters) {
  const search = new URLSearchParams();
  for (const [name, value] of Object.entries(parameters)) if (value !== "" && value !== null && value !== undefined) search.set(name, value);
  return search.toString() ? `?${search}` : "";
}

function toast(text, kind = "success") {
  const node = el("div", { class: `toast ${kind === "error" ? "error" : ""}`, role: kind === "error" ? "alert" : "status", text });
  document.getElementById("toasts").append(node);
  setTimeout(() => node.remove(), 5000);
}

// --- Page pieces -----------------------------------------------------------------------

function liveStatus() {
  if (!lastStatus) return null;
  const online = Boolean(lastStatus.local_worker);
  return el("span", { class: `live ${online ? "online" : "offline"}` }, el("span", { class: "dot" }), online ? "Worker online" : "No worker heartbeat");
}

function refreshButton(onclick) {
  return el("button", { type: "button", class: "btn", onclick }, icon("refresh"), "Refresh");
}

function head(title, subtitle, ...right) {
  return el("div", { class: "adm-head" },
    el("div", {}, el("h1", { text: title }), subtitle ? el("p", { text: subtitle }) : null),
    el("div", { class: "adm-head-right" }, liveStatus(), right));
}

function cardHead(iconName, color, title, subtitle, end) {
  return el("div", { class: "card-head" }, iconTile(iconName, color),
    el("div", {}, el("h2", { text: title }), subtitle ? el("p", { text: subtitle }) : null),
    end ? el("div", { class: "end" }, end) : null);
}

function iconCard(iconName, color, title, subtitle, ...content) {
  return el("section", { class: "card" }, cardHead(iconName, color, title, subtitle), content);
}

function stat(label, value, note, kind = "") {
  return el("div", { class: `stat ${kind}` }, el("div", { class: "label", text: label }),
    el("div", { class: "value" }, value), note ? el("div", { class: "note" }, note) : null);
}

function unit(value, suffix) {
  return [String(value), el("small", { text: suffix })];
}

function badge(text, kind = "quiet") {
  return el("span", { class: `badge ${kind}`, text });
}

function statusBadge(status) {
  return badge(status || "unknown", STATUS_KIND[status] || "quiet");
}

function facts(pairs) {
  const list = el("dl", { class: "facts" });
  for (const [label, value] of pairs) {
    if (value === undefined) continue;
    list.append(el("dt", { text: label }), el("dd", {}, value === null || value === "" ? "–" : value));
  }
  return list;
}

function emptyState(text, iconName = "empty") {
  return el("div", { class: "empty" }, icon(iconName), el("span", { text }));
}

function skeleton(kind = "list") {
  const bone = (size = "") => el("div", { class: `bone ${size}` });
  if (kind === "dashboard") {
    return el("div", { class: "skeleton", "aria-label": "Loading" },
      el("div", { class: "row" }, bone("tall"), bone("tall"), bone("tall"), bone("tall")), bone("huge"));
  }
  return el("div", { class: "skeleton", "aria-label": "Loading" }, bone(), bone(), bone(), bone());
}

function alertBox(kind, text, iconName) {
  return el("div", { class: `alert ${kind}`, role: kind === "error" ? "alert" : null },
    icon(iconName || (kind === "error" || kind === "warn" ? "alert" : "info")), el("span", { text }));
}

function errorBox(error) {
  return alertBox("error", error.message || String(error));
}

function table(columns, rows, { onRow, empty = "Nothing to show", emptyIcon } = {}) {
  if (!rows || !rows.length) return emptyState(empty, emptyIcon);
  const headRow = el("tr", {}, columns.map((column) => el("th", { scope: "col", class: column.num ? "num" : null, text: column.label })));
  const body = rows.map((row) => {
    const line = el("tr", { class: onRow ? "clickable" : null },
      // On phones each row becomes a card, labelled from data-label.
      columns.map((column) => el("td", { class: column.num ? "num" : null, "data-label": column.label },
        column.render ? column.render(row) : (row[column.key] ?? "–"))));
    if (onRow) {
      line.tabIndex = 0;
      line.addEventListener("click", () => onRow(row));
      line.addEventListener("keydown", (event) => { if (event.key === "Enter") onRow(row); });
    }
    return line;
  });
  return el("div", { class: "table-wrap" }, el("table", { class: "admin-table" }, el("thead", {}, headRow), el("tbody", {}, body)));
}

function meter(value, limit, label) {
  const share = limit ? Math.min(1, value / limit) : 0;
  const bar = el("div", { class: `meter-fill ${share >= 0.9 ? "bad" : share >= 0.7 ? "warn" : ""}` });
  bar.style.width = `${Math.round(share * 100)}%`;
  return el("div", { class: "meter", role: "img", "aria-label": `${label}: ${Math.round(share * 100)}%` },
    el("div", { class: "meter-track" }, bar),
    el("div", { class: "meter-text" }, el("span", { text: label }), el("span", { text: `${Math.round(share * 100)}%` })));
}

function segmented(options, selected, onChange) {
  const group = el("div", { class: "seg", role: "group" });
  for (const [value, label] of options) {
    const button = el("button", { type: "button", "aria-pressed": String(value === selected), text: label });
    button.addEventListener("click", () => {
      for (const other of group.children) other.setAttribute("aria-pressed", "false");
      button.setAttribute("aria-pressed", "true");
      onChange(value);
    });
    group.append(button);
  }
  return group;
}

// Colour-coded filter buttons, like the website's quick buttons.
function chips(options, selected, onChange) {
  const group = el("div", { class: "chips", role: "group" });
  for (const [value, label, color] of options) {
    const button = el("button", { type: "button", class: `qbtn ${color}`, "aria-pressed": String(value === selected), text: label });
    button.addEventListener("click", () => {
      for (const other of group.children) other.setAttribute("aria-pressed", "false");
      button.setAttribute("aria-pressed", "true");
      onChange(value);
    });
    group.append(button);
  }
  return group;
}

function qbtn(text, color, onclick) {
  return el("button", { type: "button", class: `qbtn ${color}`, text, onclick });
}

function select(options, selected) {
  return el("select", { class: "pw-select" }, options.map(([value, label]) =>
    el("option", { value, text: label, selected: value === selected })));
}

function field(label, control, hint) {
  return el("label", { class: "pw-field" }, el("span", { class: "pw-label" }, label), control, hint ? el("span", { class: "pw-hint", text: hint }) : null);
}

function input(attributes = {}) {
  return el("input", {
    class: "pw-input", type: "text", autocomplete: "off", spellcheck: "false",
    // No field here is a sign-in: password managers are asked to leave them alone.
    "data-1p-ignore": "true", "data-lpignore": "true", "data-bwignore": "true", "data-form-type": "other",
    ...attributes,
  });
}

function searchBox(attributes) {
  const box = input(attributes);
  return { box, node: el("span", { class: "search" }, icon("search"), box) };
}

// --- Charts ----------------------------------------------------------------------------
// Columns grow from one baseline, at most 24px wide, with a rounded data end
// and a 2px gap between stacked segments. Every chart has a hover tooltip and
// a table view; two or more series get a legend.

function niceMax(value) {
  if (value <= 0) return 4;
  const power = 10 ** Math.floor(Math.log10(value));
  for (const step of [1, 2, 2.5, 5, 10]) if (step * power >= value) return step * power;
  return 10 * power;
}

function columnPath(x, y, width, height, round) {
  const r = Math.min(round, width / 2, height);
  if (r <= 0) return `M${x},${y + height}V${y}H${x + width}V${y + height}Z`;
  return `M${x},${y + height}V${y + r}Q${x},${y} ${x + r},${y}H${x + width - r}Q${x + width},${y} ${x + width},${y + r}V${y + height}Z`;
}

function columnChart({ labels, series, format = fmt, suffix = "", shortLabel = (label) => label }) {
  // Narrower on phones, so the ticks stay readable when the chart is scaled down.
  const width = main.clientWidth < 640 ? 340 : 520, height = 210, left = 40, right = 6, top = 12, bottom = 26;
  const plotWidth = width - left - right, plotHeight = height - top - bottom;
  const totals = labels.map((_, index) => series.reduce((sum, one) => sum + (one.values[index] || 0), 0));
  const max = niceMax(Math.max(0, ...totals));
  const y = (value) => top + plotHeight - (value / max) * plotHeight;
  const band = plotWidth / Math.max(1, labels.length);
  const barWidth = Math.max(2, Math.min(24, band * 0.62));
  const chart = svg("svg", { viewBox: `0 0 ${width} ${height}`, role: "img", "aria-label": series.map((one) => one.name).join(", ") });

  for (let step = 0; step <= 4; step += 1) {
    const value = (max / 4) * step;
    chart.append(svg("line", { class: step ? "gridline" : "baseline", x1: left, x2: width - right, y1: y(value), y2: y(value) }),
      svg("text", { class: "tick", x: left - 8, y: y(value) + 4, "text-anchor": "end" }, compact(value)));
  }
  const every = Math.max(1, Math.ceil(labels.length / 7));
  const container = el("div", { class: "chart" });
  const tip = el("div", { class: "tooltip", hidden: true });

  labels.forEach((label, index) => {
    const x = left + band * index + (band - barWidth) / 2;
    const highlight = svg("rect", { class: "hover-band", x: left + band * index, y: top, width: band, height: plotHeight });
    chart.append(highlight);
    let base = 0;
    const drawn = series.map((one) => ({ one, value: one.values[index] || 0 })).filter((part) => part.value > 0);
    drawn.forEach((part, position) => {
      const y0 = y(base), y1 = y(base + part.value);
      // The 2px gap in the surface colour separates touching segments.
      const segmentHeight = Math.max(1, y0 - y1 - (position > 0 ? 2 : 0));
      chart.append(svg("path", { class: part.one.cls, d: columnPath(x, y1, barWidth, segmentHeight, position === drawn.length - 1 ? 4 : 0) }));
      base += part.value;
    });
    if (index % every === 0) {
      chart.append(svg("text", { class: "tick", x: left + band * index + band / 2, y: height - 8, "text-anchor": "middle" }, shortLabel(label)));
    }
    const show = () => {
      highlight.classList.add("on");
      fill(tip, el("strong", { text: label }),
        series.map((one) => el("div", {}, el("span", {}, series.length > 1 ? el("i", { class: one.cls }) : null, one.name),
          el("b", { text: `${format(one.values[index] || 0)}${suffix}` }))),
        series.length > 1 ? el("div", {}, el("span", { text: "Total" }), el("b", { text: `${format(totals[index])}${suffix}` })) : null);
      const box = chart.getBoundingClientRect();
      tip.hidden = false;
      // Kept inside the chart, so it never runs off a narrow screen.
      const half = tip.offsetWidth / 2;
      const center = ((left + band * index + band / 2) / width) * box.width;
      tip.style.left = `${Math.max(half, Math.min(box.width - half, center))}px`;
      tip.style.top = `${(y(totals[index]) / height) * box.height}px`;
    };
    const hide = () => { highlight.classList.remove("on"); tip.hidden = true; };
    chart.append(svg("rect", {
      class: "hit", x: left + band * index, y: top, width: band, height: plotHeight + bottom, tabindex: "0",
      "aria-label": `${label}: ${series.map((one) => `${one.name} ${format(one.values[index] || 0)}`).join(", ")}`,
      onmouseenter: show, onmouseleave: hide, onfocus: show, onblur: hide,
    }));
  });
  container.append(chart, tip);
  return container;
}

function chartCard(title, subtitle, { labels, series, figure, ...options }) {
  const headParts = el("div", {}, el("h2", { text: title }), el("p", { text: subtitle }));
  if (!labels.length) return el("section", { class: "card" }, el("div", { class: "chart-head" }, headParts), emptyState("No data in this period", "billing"));
  const legend = series.length > 1
    ? el("div", { class: "legend" }, series.map((one) => el("span", {}, el("i", { class: one.cls }), one.name)))
    : null;
  const body = el("div");
  const showChart = () => fill(body, columnChart({ labels, series, ...options }));
  const showTable = () => fill(body, table(
    [{ label: "Period", key: "period" }, ...series.map((one, index) => ({ label: one.name, num: true, render: (row) => fmt(row.values[index]) }))],
    labels.map((label, index) => ({ period: label, values: series.map((one) => one.values[index] || 0) })),
  ));
  const toggle = segmented([["chart", "Chart"], ["table", "Table"]], "chart", (view) => (view === "chart" ? showChart() : showTable()));
  showChart();
  return el("section", { class: "card" },
    el("div", { class: "chart-head" }, headParts, toggle),
    figure ? el("div", { class: "chart-figure" }, figure) : null,
    legend, body);
}

function horizontalBars(items) {
  const max = Math.max(1, ...items.map((item) => item.value));
  return el("div", { class: "hbars" }, items.map((item) => {
    const bar = el("div", { class: "fill" });
    bar.style.width = `${(item.value / max) * 100}%`;
    return el("div", { class: "hbar", role: "img", "aria-label": `${item.name}: ${item.value}` },
      el("span", { class: "name", text: item.name }), el("div", { class: "track" }, bar), el("span", { class: "count", text: fmt(item.value) }));
  }));
}

// --- Modal and the two-step changes ------------------------------------------------------

function openModal({ title, subtitle, wide = false }) {
  const close = el("button", { type: "button", class: "modal-close", "aria-label": "Close", text: "×" });
  const body = el("div", { class: "modal-body" });
  const foot = el("div", { class: "modal-foot" });
  const dialog = el("div", { class: `modal ${wide ? "wide" : ""}`, role: "dialog", "aria-modal": "true", "aria-label": title },
    el("div", { class: "modal-head" }, el("div", {}, el("h2", { text: title }), subtitle ? el("p", { text: subtitle }) : null), close),
    body, foot);
  const backdrop = el("div", { class: "modal-backdrop" }, dialog);
  let timer = null;
  const done = () => {
    clearInterval(timer);
    document.removeEventListener("keydown", onKey);
    backdrop.remove();
  };
  const onKey = (event) => { if (event.key === "Escape") done(); };
  close.addEventListener("click", done);
  backdrop.addEventListener("mousedown", (event) => { if (event.target === backdrop) done(); });
  document.addEventListener("keydown", onKey);
  fill(modalRoot, backdrop);
  // Focus starts on Close, never on a button that changes something.
  close.focus();
  return { body, foot, close: done, every: (seconds, tick) => { timer = setInterval(tick, seconds * 1000); } };
}

function steps(current) {
  return el("div", { class: "steps" }, ["Reason", "Review and confirm"].map((name, index) =>
    el("span", { class: index < current ? "done" : index === current ? "on" : "", text: `${index + 1} · ${name}` })));
}

function planSummary(action, plan) {
  if (action === "user.credit") {
    return el("div", { class: "change-summary" },
      el("div", { class: "delta" }, `${fmt(plan.balance)} min`, el("span", { class: "arrow", text: "→" }), `${fmt(plan.balance_after)} min`),
      facts([["Account", plan.email || plan.user_id], ["Change", `${plan.minutes > 0 ? "+" : ""}${fmt(plan.minutes)} minutes`]]));
  }
  if (action === "users.credit_all") {
    return el("div", { class: "change-summary" },
      el("div", { class: "delta" }, `+${fmt(plan.minutes)} min`, el("span", { class: "arrow", text: "×" }), `${fmt(plan.accounts)} accounts`),
      facts([["Each account", `+${fmt(plan.minutes)} paid minutes, never expiring`], ["In all", `${fmt(plan.total)} minutes`],
        ["Accounts made later", "get none"]]));
  }
  if (action === "users.credit_all_undo") {
    return el("div", { class: "change-summary" },
      el("div", { class: "delta" }, `−${fmt(plan.taken)} min`, el("span", { class: "arrow", text: "of" }), `${fmt(plan.granted)} given`),
      facts([["Accounts it gave to", fmt(plan.accounts)], ["Taken back from", `${fmt(plan.accounts_taken_from)} accounts`],
        ["Already used, kept", `${fmt(plan.kept)} minutes: no balance goes below zero`]]));
  }
  if (action === "user.developer") {
    return el("div", { class: "change-summary" },
      el("div", { class: "delta" }, plan.developer_now ? "developer" : "regular", el("span", { class: "arrow", text: "→" }), plan.developer ? "developer" : "regular"),
      facts([["Account", plan.email || plan.user_id],
        ["Jobs", plan.developer ? "never charged; the balance stays as it is" : "charged from the balance again"]]));
  }
  if (action === "user.grant") {
    const now = plan.now, grant = plan.grant;
    const label = (g) => (g ? `${g.title || "no title"}${g.unlimited ? " · unlimited" : ""}` : "nothing");
    return el("div", { class: "change-summary" },
      el("div", { class: "delta" }, label(now), el("span", { class: "arrow", text: "→" }), label(grant)),
      facts([["Account", plan.email], ["Shown with", grant ? grant.shown_reason || "–" : "–"],
        ["Jobs", grant && grant.unlimited ? "never charged; the longest video any plan allows" : "charged as their plan says"]]));
  }
  if (action === "announce.add") {
    return el("div", { class: "change-summary" },
      plan.replaces ? alertBox("warn", `Replaces the announcement ${plan.id}`) : null,
      announcementText(plan.title, plan.blocks),
      facts([["ID", plan.id], ["Severity", badge(plan.severity, SEVERITY_KIND[plan.severity])], ["For", plan.audience],
        ["When", windowText(plan)], ["Link", plan.link], ["Languages", plan.languages.join(", ")],
        ["Users can hide it", plan.dismissible ? "yes" : "no"]]));
  }
  if (action === "ads.add") {
    const images = [...plan.images.filter((id) => !plan.new_images.some((image) => image.id === id)).map(adImageUrl)];
    return el("div", { class: "change-summary" },
      plan.replaces ? alertBox("warn", `Replaces the ad ${plan.id}`) : null,
      adPreview(plan, images),
      facts([["ID", plan.id], ["Images", plural(plan.images.length, "image", "images")],
        ["New images", plan.new_images.length ? plan.new_images.map((image) => `${image.media_type.replace("image/", "")}, ${bytes(image.bytes)}`).join("; ") : "none"]]));
  }
  if (action === "ads.show") {
    return el("div", { class: "change-summary" }, facts([["Ad", plan.product], ["From", plan.source === "app" ? "the app's own" : "this server"],
      ["Asked for", span(plan.for_seconds)]]));
  }
  if (action === "job.cancel") {
    const charge = !plan.billed ? "nothing (billing is off)" : plan.refund ? "nothing (refund)" : `${fmt(plan.charge)} of ${fmt(plan.full_cost)} minutes`;
    return el("div", { class: "change-summary" }, facts([["Job", el("span", { class: "mono", text: plan.job_id })], ["Now", statusBadge(plan.status)],
      ["Progress", `${Math.round((plan.progress || 0) * 100)}%`], ["Backend", plan.backend], ["Charged", charge]]));
  }
  return el("div", { class: "change-summary" }, facts(Object.entries(plan).map(([key, value]) => [key.replaceAll("_", " "),
    typeof value === "boolean" ? (value ? "yes" : "no") : key.startsWith("expires") ? (value ? `for ${span(value)}` : "until removed") : value])));
}

// Every change: why, then the plan from the server, then one confirmation
// within two minutes. The server keeps what was reviewed.
// back, when given, reopens what the change was made in, such as a form.
function change(action, args, { title, describe, after, back }) {
  const modal = openModal({ title });
  const reason = input({ maxlength: "300", placeholder: REASON_REQUIRED.has(action) ? "Required; no email addresses" : "Optional; no email addresses" });
  const review = el("button", { type: "button", class: "btn gold", text: "Review" });
  const message = el("div");
  append(modal.body, [steps(0), describe ? el("div", { class: "pw-field" }, describe) : null,
    field("Reason, kept in the audit log", reason), message]);
  const backButton = back ? el("button", { type: "button", class: "btn", text: "Back to editing", onclick: () => { modal.close(); back(); } }) : null;
  append(modal.foot, [el("button", { type: "button", class: "btn", text: "Cancel", onclick: modal.close }), backButton, review]);
  review.addEventListener("click", async () => {
    review.disabled = true;
    try {
      const planned = await post("/api/actions/plan", { action, args, reason: reason.value });
      confirmStep(modal, action, planned, after, back);
    } catch (error) {
      fill(message, errorBox(error));
      review.disabled = false;
    }
  });
}

function confirmStep(modal, action, planned, after, back) {
  const confirm = el("button", { type: "button", class: `btn ${planned.serious ? "danger solid" : "gold"}`, text: "Confirm" });
  const countdown = el("span", { class: "countdown" });
  const message = el("div");
  let left = planned.expires_in;
  const tick = () => {
    left -= 1;
    countdown.textContent = left > 0 ? `Expires in ${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}` : "Expired: start again";
    if (left <= 0) confirm.disabled = true;
  };
  tick();
  modal.every(1, tick);
  // Some changes ask for a phrase typed, which the server checks too.
  const typed = planned.type_to_confirm ? input({ "aria-label": `Type ${planned.type_to_confirm}`, autocomplete: "off" }) : null;
  if (typed) {
    confirm.disabled = true;
    typed.addEventListener("input", () => { confirm.disabled = left <= 0 || typed.value.trim() !== planned.type_to_confirm; });
  }
  fill(modal.body, steps(1),
    planned.serious ? alertBox("warn", "This affects users at once.") : null,
    planSummary(action, planned.plan),
    el("p", { class: "pw-hint" }, "Reason: ", planned.reason || "none given"),
    typed ? field(el("span", {}, "Type ", el("strong", { class: "mono", text: planned.type_to_confirm }), " to confirm"), typed) : null,
    message);
  fill(modal.foot, countdown, el("button", { type: "button", class: "btn", text: "Back out", onclick: modal.close }),
    back ? el("button", { type: "button", class: "btn", text: "Back to editing", onclick: () => { modal.close(); back(); } }) : null,
    confirm);
  confirm.addEventListener("click", async () => {
    confirm.disabled = true;
    try {
      const done = await post("/api/actions/apply", { token: planned.token, confirm: typed ? typed.value : null });
      modal.close();
      toast(`${done.title}: done`);
      (after || rerender)();
    } catch (error) {
      fill(message, errorBox(error));
    }
  });
}

function canChange(action) {
  return me && me.actions.includes(action);
}

// --- Sidebar counts ----------------------------------------------------------------------

function updateCounts(state) {
  lastStatus = state;
  const jobs = state.jobs.queued + state.jobs.processing;
  document.getElementById("count-jobs").textContent = jobs ? String(jobs) : "";
  const controls = state.controls;
  const active = [controls.paused !== null, controls.links_off !== null, controls.per_user_limit !== null, controls.blocked_users > 0].filter(Boolean).length;
  const limits = document.getElementById("count-limits");
  limits.textContent = active ? String(active) : "";
  limits.className = `count ${controls.paused !== null || controls.links_off !== null ? "alert-count" : ""}`;
  // The folded menu shows that a section needs attention.
  document.getElementById("menu-dot").hidden = !document.querySelector(".adm-nav .count.alert-count:not(:empty)");
}

async function loadStatus() {
  const state = await api("/api/status");
  updateCounts(state);
  return state;
}

// --- Overview ----------------------------------------------------------------------------

async function overview() {
  fill(main, head("Overview", "What the server is doing now"), skeleton("dashboard"));
  let state;
  try {
    state = await loadStatus();
  } catch (error) {
    fill(main, head("Overview", "What the server is doing now", refreshButton(() => overview())), errorBox(error));
    return;
  }
  const jobs = state.jobs;
  const worker = state.local_worker;
  const remote = state.remote;
  const notice = state.maintenance;
  const controls = state.controls;
  const active = [
    controls.paused !== null ? badge("submissions paused", "warn") : null,
    controls.links_off !== null ? badge("links off", "warn") : null,
    controls.per_user_limit !== null ? badge(`per-user limit ${controls.per_user_limit}`, "info") : null,
    controls.blocked_users ? badge(plural(controls.blocked_users, "blocked user", "blocked users"), "bad") : null,
  ].filter(Boolean);
  const refused = (state.video_sites || []).filter((site) => site.refused || site.recovering);
  const section = (view, iconName, color, title, text, summary) => el("button", { type: "button", class: "ov-card", onclick: () => open(view) },
    iconTile(iconName, color), el("h3", { text: title }), el("p", { text }), el("div", { class: "summary", text: summary }));

  fill(main,
    head("Overview", `Updated ${when(Date.now() / 1000)} · refreshes every ${REFRESH_SECONDS} s`, refreshButton(() => overview())),
    notice ? alertBox("warn", `Planned ${notice.action}: ${notice.message}`) : null,
    controls.paused !== null ? alertBox("warn", `New transcriptions are paused: ${controls.paused}`) : null,
    state.api_leader ? null : alertBox("warn", "No API replica leads: backups and the abandoned job check are not running. Is the API up?"),
    el("div", { class: "stats" },
      el("div", { class: "stat lit" }, el("div", { class: "label", text: "Places used" }),
        el("div", { class: "value" }, unit(fmt(state.places.used), `/ ${fmt(state.places.limit)}`)),
        meter(state.places.used, state.places.limit || 1, "MAX_ACTIVE_JOBS")),
      stat("Queued", fmt(jobs.queued), `${fmt(jobs.preparing + jobs.uploading)} being checked or uploaded`),
      stat("Processing", fmt(jobs.processing), `${fmt(state.backends.local)} local · ${fmt(state.backends.remote)} remote`),
      stat("Local worker", worker ? (worker.count > 1 ? `${fmt(worker.count)} online` : "Online") : "No heartbeat",
        worker ? `${worker.capacity} at once · avg ${span(worker.average_job_seconds)} · seen ${ago(worker.updated_at)}` : "Check the worker's log", worker ? "" : "alarm"),
      stat("Ensemble", state.ensemble ? "On" : "Off",
        state.ensemble ? (worker ? `${fmt(worker.ensemble)} of ${fmt(worker.count)} workers take them` : "No worker is running") : "WORKER_ENSEMBLE=false"),
      stat("Remote", remote.enabled ? unit(fmt(remote.in_use), `/ ${fmt(remote.limit)}`) : "Off", remote.enabled ? "jobs on RunPod" : "OUTSOURCE_PROVIDER=none")),
    el("div", { class: "ov-grid" },
      section("jobs", "jobs", "blue", "Jobs", "Recent jobs with their full errors; cancel a stuck one.", `${fmt(jobs.queued)} queued · ${fmt(jobs.processing)} processing`),
      section("users", "users", "violet", "Users", "Find an account: balance, purchases, history; change it or block it.", "Search by part of an address"),
      section("billing", "billing", "gold", "Billing", "Minutes sold, given, and used; jobs per backend; remote GPU time.", "Charts per day or month"),
      section("limits", "limits", active.length ? "red" : "green", "Limits", "Pause submissions, turn links off, block users, per-user limit.", active.length ? plural(active.length, "control active", "controls active") : "Nothing limited"),
      section("audit", "audit", "teal", "Audit log", "Every admin action, from the command line and this page.", "Who did what, and why"),
      section("access", "access", "red", "Access", "Lower this page's access, for example when a device is lost.", `Now ${me.effective}`)),
    el("h2", { class: "section-title" }, "Server", el("small", { text: "live" })),
    el("div", { class: "grid two" },
      iconCard("jobs", "blue", "Jobs by status", "In Redis now", horizontalBars(Object.entries(jobs).map(([name, value]) => ({ name, value })))),
      iconCard("disk", "teal", "Disk", state.disk ? state.disk.path : "Data folder not mounted",
        state.disk ? [
          facts([["Job files", bytes(state.disk.jobs_bytes)], ["Free", `${bytes(state.disk.free_bytes)} of ${bytes(state.disk.total_bytes)}`]]),
          meter(state.disk.total_bytes - state.disk.free_bytes, state.disk.total_bytes, "Used"),
          state.disk.virtual_disk ? el("p", { class: "muted", text: "Docker Desktop's virtual disk: its limit, not the host's drive, which may have less free." }) : null,
        ] : emptyState("No data folder", "disk")),
      iconCard("queue", "violet", "Queues", "Messages not finished yet, including taken ones",
        table([{ label: "Queue", key: "queue" }, { label: "Messages", num: true, key: "messages" }, { label: "Dead", num: true, render: (row) => (row.dead ? badge(String(row.dead), "bad") : "0") }],
          Object.entries(state.queues).map(([queue, counts]) => ({ queue, ...counts })))),
      iconCard("backup", "green", "Billing backups", null, facts([
        ["On this disk", fmt(state.backups.count)],
        ["Newest", state.backups.newest_at ? ago(state.backups.newest_at) : badge("none", "bad")],
        ["Off-site", !state.backups.offsite ? "off" : state.backups.offsite.error
          ? el("span", {}, badge("failing", "bad"), " ", state.backups.offsite.error)
          : `last copy ${ago(state.backups.offsite.succeeded_at)}`],
      ])),
      iconCard("shield", "gold", "Controls", "Temporary limits",
        active.length ? el("div", { class: "chips" }, active) : el("p", { class: "secondary", text: "None active" })),
      iconCard("video", "red", "Video sites", "Refusing this server, or recovering",
        refused.length ? table([{ label: "Site", key: "site" }, { label: "State", render: (row) => badge(row.refused ? "refused" : "recovering", row.refused ? "bad" : "warn") }], refused)
          : el("p", { class: "secondary", text: "All sites accepted" }),
        !state.youtube_account ? null : state.youtube_account.ok
          ? el("p", { class: "secondary", text: `YouTube account signs in, checked ${ago(state.youtube_account.at)}` })
          : alertBox("warn", `The YouTube account does not work: ${state.youtube_account.reason}. Sign in again and replace its cookies.`))),
  );
}

// --- Jobs ------------------------------------------------------------------------------------

// "piano", "ensemble", or "piano cover level2" for a job of before ensemble jobs replaced piano covers, while it
// still has its style.
function modeLabel(row) {
  return row.style ? `piano cover ${row.style}` : row.mode === "ensemble" || row.mode === "arrangement" ? "ensemble" : "piano";
}

function jobs() {
  const filters = { status: "", backend: "", mode: "", user: "", since: "1d" };
  const results = el("div");
  const load = async () => {
    fill(results, skeleton());
    try {
      const rows = await api("/api/jobs" + query({ ...filters, limit: 100 }));
      fill(results, el("section", { class: "card" }, table([
        { label: "Created", render: (row) => when(row.created_at) },
        { label: "Job", render: (row) => el("span", { class: "mono", text: shortId(row.job_id) }) },
        { label: "User", render: (row) => row.email || row.user_id || "–" },
        { label: "Status", render: (row) => statusBadge(row.status) },
        { label: "Mode", render: modeLabel },
        { label: "Backend", key: "backend" },
        { label: "Length", num: true, render: (row) => span(row.duration_seconds) },
        { label: "Error", render: (row) => (row.error ? el("span", { class: "err", text: String(row.error).split("\n")[0].slice(0, 70) }) : "–") },
      ], rows, { onRow: (row) => openJob(row.job_id), empty: "No jobs match", emptyIcon: "jobs" })));
    } catch (error) {
      fill(results, errorBox(error));
    }
  };
  const user = searchBox({ placeholder: "email or user ID" });
  user.box.addEventListener("change", () => { filters.user = user.box.value.trim(); load(); });
  const backend = select([["", "Any backend"], ["local", "Local"], ["remote", "Remote"]], "");
  backend.addEventListener("change", () => { filters.backend = backend.value; load(); });
  const mode = select([["", "Any mode"], ["piano", "Piano"], ["ensemble", "Ensemble"]], "");
  mode.addEventListener("change", () => { filters.mode = mode.value; load(); });
  const since = select([["1h", "Last hour"], ["1d", "Last day"], ["7d", "Last 7 days"], ["30d", "Last 30 days"]], "1d");
  since.addEventListener("change", () => { filters.since = since.value; load(); });
  fill(main,
    head("Jobs", "From job records, kept for 30 days; open one for everything known about it", refreshButton(load)),
    el("div", { class: "toolbar" }, chips([["", "All", "c-grey"], ["queued", "Queued", "c-blue"], ["processing", "Processing", "c-gold"],
      ["failed", "Failed", "c-red"], ["completed", "Completed", "c-green"], ["cancelled", "Cancelled", "c-violet"]],
      "", (value) => { filters.status = value; load(); })),
    el("div", { class: "filters" }, field("User", user.node), field("Backend", backend), field("Mode", mode), field("Created", since)),
    results);
  load();
}

async function openJob(job) {
  const modal = openModal({ title: `Job ${shortId(job)}`, subtitle: job, wide: true });
  modal.body.append(skeleton());
  try {
    const details = await api(`/api/jobs/${encodeURIComponent(job)}`);
    const live = details.live || {};
    const record = details.record || {};
    const status = live.status || record.status;
    const error = record.error || live.error_detail || live.error;
    fill(modal.body,
      facts([["Status", statusBadge(status)], ["User", record.email || record.user_id || live.user_id],
        ["Source", record.source_url || live.source_url || record.source], ["Mode", modeLabel({ mode: live.mode || record.mode, style: live.style || record.style })], ["Backend", live.backend || record.backend],
        ["Progress", live.progress !== undefined ? `${Math.round(Number(live.progress) * 100)}%` : undefined],
        ["Created", when(record.created_at)], ["Started", when(record.started_at)], ["Finished", when(record.finished_at)],
        ["Length", span(record.duration_seconds)], ["Cost", record.cost_minutes !== undefined && record.cost_minutes !== null ? `${fmt(record.cost_minutes)} minutes` : undefined],
        ["Reservation", details.reservation ? `${details.reservation.status}, ${fmt(details.reservation.reserved_minutes)} reserved` : undefined],
        ["Variants", details.variants ? details.variants.join(", ") : undefined],
        ["Files", details.files ? details.files.join(", ") || "none" : undefined],
        ["In Redis", details.live ? "yes" : "no: ended over an hour ago, or never queued"]]),
      error ? el("div", { class: "error-item" }, el("strong", { text: "Error · users never see this" }),
        el("div", { class: "first", text: String(error).split("\n")[0] }),
        String(error).includes("\n") ? el("details", {}, el("summary", { text: "Full error" }), el("pre", { text: error })) : null) : null);
    if (canChange("job.cancel") && (status === "queued" || status === "processing")) {
      const refund = el("input", { type: "checkbox" });
      modal.foot.append(el("label", { class: "pw-check" }, refund, "Refund: charge nothing"),
        qbtn("Cancel job", "c-red", () => {
          change("job.cancel", { job: details.job_id, refund: refund.checked }, { title: `Cancel job ${shortId(details.job_id)}`,
            describe: el("p", { class: "secondary", text: refund.checked ? "Charged nothing." : "Charged like a user's own cancellation." }) });
        }));
    }
    modal.foot.append(el("button", { type: "button", class: "btn", text: "Close", onclick: modal.close }));
  } catch (error) {
    fill(modal.body, errorBox(error));
  }
}

// --- Users -----------------------------------------------------------------------------------

function users() {
  const text = searchBox({ placeholder: "part of an email address, at least 3 characters" });
  const results = el("div", {}, emptyState("Search for an account by part of its email address", "users"));
  const search = async () => {
    fill(results, skeleton());
    try {
      const rows = await api("/api/users" + query({ text: text.box.value.trim() }));
      fill(results, el("section", { class: "card" }, table([
        { label: "Email", render: (row) => row.email || "–" },
        { label: "Title", render: (row) => (row.title || row.unlimited ? badge(row.title || "unlimited", "violet") : "–") },
        { label: "User ID", render: (row) => el("span", { class: "mono", text: row.user_id }) },
        { label: "Paid", num: true, render: (row) => fmt(row.minutes) },
        { label: "Monthly", num: true, render: (row) => fmt(row.monthly_minutes) },
        { label: "Role", render: (row) => (row.developer ? badge("developer", "violet") : "–") },
      ], rows, { onRow: (row) => openUser(row.user_id), empty: "No user matches", emptyIcon: "users" })));
    } catch (error) {
      fill(results, errorBox(error));
    }
  };
  text.box.addEventListener("keydown", (event) => { if (event.key === "Enter") search(); });
  const giveAll = canChange("users.credit_all") ? qbtn("Give everyone minutes", "c-gold", creditAllDialog) : null;
  const grantList = el("div");
  fill(main,
    head("Users", "Opening an account is written to the audit log", giveAll),
    el("div", { class: "filters" }, field("Find", text.node), el("div", { class: "pw-field" }, el("button", { type: "button", class: "btn gold", onclick: search }, icon("search"), "Find"))),
    results, grantList);
  showGrants(grantList);
}

async function openUser(who) {
  currentView = "users";
  setCurrent("users");
  fill(main, head("Account", null), skeleton("dashboard"));
  let account;
  try {
    account = await api(`/api/users/${encodeURIComponent(who)}`);
  } catch (error) {
    fill(main, head("Account", null), errorBox(error));
    return;
  }
  const name = account.email || account.user_id;
  const actions = [qbtn("← Users", "c-grey", () => open("users"))];
  if (canChange("user.credit")) actions.push(qbtn("Change balance", "c-gold", () => creditDialog(account)));
  if (canChange("user.developer")) {
    const developer = !account.developer;
    actions.push(qbtn(developer ? "Make developer" : "End developer", developer ? "c-violet" : "c-grey", () =>
      change("user.developer", { user: account.user_id, developer }, {
        title: developer ? `Make ${name} a developer` : `End the developer account of ${name}`,
        describe: el("p", { class: "secondary", text: developer
          ? "Their jobs are never charged, and the app shows them the developer extras: unlimited minutes, the developer background, job details and the server's state."
          : "Their jobs are charged from their balance again, and the app hides the developer extras." }),
        after: () => openUser(account.user_id),
      })));
  }
  if (canChange("user.grant")) {
    actions.push(qbtn(account.grant ? "Change title" : "Give title", "c-violet", () => grantDialog(account)));
  }
  if (account.blocked && canChange("limits.unblock")) {
    actions.push(qbtn("Unblock", "c-green", () => change("limits.unblock", { user: account.user_id }, { title: `Unblock ${name}`, after: () => openUser(account.user_id) })));
  } else if (!account.blocked && canChange("limits.block")) {
    actions.push(qbtn("Block", "c-red", () => blockDialog(account)));
  }
  fill(main,
    el("div", { class: "adm-head" },
      el("div", { class: "profile" }, el("div", { class: "avatar", text: (name || "?").charAt(0) }),
        el("div", {}, el("h1", { text: name }), el("p", { text: account.user_id }))),
      el("div", { class: "adm-head-right" }, account.developer ? badge("developer", "violet") : null,
        account.grant ? badge(account.grant.title || "unlimited", "violet") : null,
        account.blocked ? badge("blocked", "bad") : badge("active", "good"), el("div", { class: "chips" }, actions))),
    account.developer ? alertBox("info", "A developer's account: their jobs are never charged. The balance below stays as it is.") : null,
    account.blocked ? alertBox("error", `Blocked${account.blocked.expires_in ? ` for ${span(account.blocked.expires_in)} more` : ""}: ${account.blocked.reason || "no reason given"}`) : null,
    account.minutes < 0 ? alertBox("warn", "The paid balance is negative: a refunded purchase's minutes were already used.") : null,
    el("div", { class: "stats" },
      stat("Paid", unit(fmt(account.minutes), "min"), "never expire", "lit"),
      stat("Monthly", unit(fmt(account.monthly_minutes), "min"), "spent first"),
      stat("Reserved", unit(fmt(account.reserved_minutes), "min"), "by running jobs"),
      stat("Available", unit(fmt(account.available_minutes), "min")),
      account.free_minutes ? stat("Monthly renewal", account.free_minutes.next_grant_at ? when(account.free_minutes.next_grant_at) : "next request",
        `last given ${when(account.free_minutes.last_grant_at)}`) : null),
    el("div", { class: "grid two" },
      iconCard("billing", "gold", "Balance changes", "Newest first", table([
        { label: "When", render: (row) => when(row.at) }, { label: "Kind", render: (row) => badge(row.kind, row.kind === "used" || row.kind === "expired" ? "quiet" : row.kind === "voided" ? "bad" : row.kind === "admin" ? "violet" : "good") },
        { label: "Balance", render: (row) => row.pool || "paid" },
        { label: "Minutes", num: true, render: (row) => `${row.minutes > 0 ? "+" : ""}${fmt(row.minutes)}` },
        { label: "Note", render: (row) => row.note || "–" },
      ], account.balance_changes, { empty: "No changes recorded" })),
      iconCard("backup", "green", "Purchases", "Without purchase tokens", table([
        { label: "Product", key: "product_id" }, { label: "Provider", render: (row) => (row.provider === "stripe" ? "Stripe" : "Google Play") }, { label: "Order", render: (row) => el("span", { class: "mono", text: row.order_id || "–" }) },
        { label: "Minutes", num: true, render: (row) => fmt(row.minutes) },
        { label: "Voided", render: (row) => (row.voided_at ? badge(when(row.voided_at), "bad") : "–") },
      ], account.purchases, { empty: "No purchases" }))),
    el("h2", { class: "section-title" }, "Recent jobs", el("small", { text: "open one for details" })),
    el("section", { class: "card" }, table([
      { label: "Created", render: (row) => when(row.created_at) },
      { label: "Job", render: (row) => el("span", { class: "mono", text: shortId(row.job_id) }) },
      { label: "Status", render: (row) => statusBadge(row.status) },
      { label: "Mode", render: modeLabel },
      { label: "Length", num: true, render: (row) => span(row.duration_seconds) },
      { label: "Cost", num: true, render: (row) => fmt(row.cost_minutes) },
    ], account.jobs, { onRow: (row) => openJob(row.job_id), empty: "No jobs", emptyIcon: "jobs" })));
}

// A title the apps show on the account's balance, the reason shown with it, and unlimited transcriptions.
function grantDialog(account) {
  const grant = account.grant || {};
  const title = input({ type: "text", maxlength: "24", placeholder: "Unlimited", value: grant.title || "" });
  const shown = input({ type: "text", maxlength: "280", placeholder: "Thank you for helping test Piano Weave", value: grant.shown_reason || "" });
  const unlimited = el("input", { type: "checkbox", checked: grant.unlimited !== undefined ? Boolean(grant.unlimited) : true });
  const name = account.email || account.user_id;
  const modal = openModal({ title: `Title of ${name}`, subtitle: "Shown on their balance in the app, with the reason, on any server" });
  const message = el("div");
  modal.body.append(field("Title", title, "At most 24 characters"), field("Reason shown to them", shown, "Optional; a warm line"),
    el("div", { class: "pw-field check-field" }, el("label", { class: "pw-check" }, unlimited, "Unlimited transcriptions"),
      el("span", { class: "pw-hint", text: "Jobs never charged; videos as long as any plan allows" })), message);
  const send = (off) => {
    if (!off && !title.value.trim() && !unlimited.checked) { fill(message, errorBox(new Error("Give a title, unlimited transcriptions, or both"))); return; }
    modal.close();
    change("user.grant", { user: account.email || account.user_id, title: title.value, shown_reason: shown.value, unlimited: unlimited.checked, off },
      { title: off ? `End the title of ${name}` : `Give ${name} a title`, after: () => openUser(account.user_id) });
  };
  modal.foot.append(el("button", { type: "button", class: "btn", text: "Cancel", onclick: modal.close }));
  if (account.grant) modal.foot.append(el("button", { type: "button", class: "btn", text: "End it", onclick: () => send(true) }));
  modal.foot.append(el("button", { type: "button", class: "btn gold", text: "Next", onclick: () => send(false) }));
}

function creditDialog(account) {
  const direction = { value: "add" };
  const minutes = input({ type: "number", min: "1", max: String(me.credit_limit), step: "1", inputmode: "numeric", placeholder: "minutes" });
  const modal = openModal({ title: `Change the balance of ${account.email || account.user_id}`, subtitle: `Now ${fmt(account.minutes)} minutes` });
  const message = el("div");
  modal.body.append(
    el("div", { class: "pw-field" }, segmented([["add", "Add minutes"], ["take", "Take minutes away"]], "add", (value) => { direction.value = value; })),
    field("Minutes", minutes, `At most ${me.credit_limit} at once from this page`), message);
  modal.foot.append(el("button", { type: "button", class: "btn", text: "Cancel", onclick: modal.close }),
    el("button", { type: "button", class: "btn gold", text: "Next", onclick: () => {
      const count = Number.parseInt(minutes.value, 10);
      if (!Number.isInteger(count) || count < 1) { fill(message, errorBox(new Error("Give a whole number of minutes"))); return; }
      modal.close();
      change("user.credit", { user: account.user_id, minutes: direction.value === "add" ? count : -count },
        { title: `${direction.value === "add" ? "Add" : "Take away"} ${count} minutes`, after: () => openUser(account.user_id) });
    } }));
}

// The latest grants to every account, each with Undo while it can be undone.
async function showGrants(node) {
  let rows;
  try {
    rows = await api("/api/grants");
  } catch (error) {
    return;
  }
  if (!rows.length) return;
  const undo = canChange("users.credit_all_undo");
  fill(node, el("section", { class: "card" }, el("h2", { text: "Grants to every account" }), table([
    { label: "When", render: (row) => when(row.at) },
    { label: "Each", num: true, render: (row) => (row.minutes === undefined ? "–" : `+${fmt(row.minutes)}`) },
    { label: "Accounts", num: true, render: (row) => (row.accounts === undefined ? "–" : fmt(row.accounts)) },
    { label: "Reason", render: (row) => row.reason || "–" },
    { label: "", render: (row) => row.undone_at ? badge("undone")
      : undo ? qbtn("Undo", "c-grey", () => change("users.credit_all_undo", { grant: row.grant_id }, {
        title: "Undo a grant to every account",
        describe: el("p", { class: "secondary", text: "Each account gives back the minutes it still has, at most the grant; minutes already used stay, so no balance goes below zero." }),
        after: () => open("users"),
      })) : "–" },
  ], rows, { empty: "None yet" })));
}

// Minutes for every account: the amount, then why, then the plan with the
// number of accounts, confirmed by typing a phrase the server checks.
function creditAllDialog() {
  const minutes = input({ type: "number", min: "1", max: String(me.credit_all_limit), step: "1", inputmode: "numeric", placeholder: "minutes" });
  const modal = openModal({ title: "Give every account minutes" });
  const message = el("div");
  modal.body.append(
    alertBox("warn", "Every account gets them at once, as paid minutes that never expire. This cannot be undone from the page."),
    field("Minutes for each account", minutes, `1 to ${me.credit_all_limit} from this page; more with the command line`), message);
  modal.foot.append(el("button", { type: "button", class: "btn", text: "Cancel", onclick: modal.close }),
    el("button", { type: "button", class: "btn gold", text: "Next", onclick: () => {
      const count = Number.parseInt(minutes.value, 10);
      if (!Number.isInteger(count) || count < 1 || count > me.credit_all_limit) {
        fill(message, errorBox(new Error(`Give a whole number of minutes from 1 to ${me.credit_all_limit}`)));
        return;
      }
      modal.close();
      change("users.credit_all", { minutes: count }, { title: `Give ${count} minutes to every account`, after: () => open("users") });
    } }));
}

function blockDialog(account) {
  const duration = select(DURATIONS, "1d");
  const modal = openModal({ title: `Block ${account.email || account.user_id}` });
  modal.body.append(el("p", { class: "secondary pw-field", text: "They cannot start transcriptions or check a link's cost. Running jobs continue; they never see the reason." }),
    field("For", duration));
  modal.foot.append(el("button", { type: "button", class: "btn", text: "Cancel", onclick: modal.close }),
    el("button", { type: "button", class: "btn danger", text: "Next", onclick: () => {
      modal.close();
      change("limits.block", { user: account.user_id, for: duration.value || null }, { title: `Block ${account.email || account.user_id}`, after: () => openUser(account.user_id) });
    } }));
}

// --- Billing -----------------------------------------------------------------------------------

function billing() {
  const settings = { per: "day", since: "30d" };
  const results = el("div");
  const price = input({ type: "number", min: "0", step: "0.01", placeholder: "e.g. 1.20", inputmode: "decimal" });
  const load = async () => {
    fill(results, skeleton("dashboard"));
    let report;
    try {
      report = await api("/api/billing" + query(settings));
    } catch (error) {
      fill(results, errorBox(error));
      return;
    }
    const parts = [];
    const short = (label) => (settings.per === "day" ? label.slice(5) : label);
    const per = settings.per;
    if (report.minutes) {
      const totals = report.minutes.total;
      const periods = report.minutes.periods;
      parts.push(el("div", { class: "stats" }, ...[
        stat("Sold", unit(fmt(totals.purchase), "min"), "real purchases", "lit"),
        stat("Plans", unit(fmt(totals.plans), "min"), "real subscriptions, monthly minutes"),
        stat("Test", unit(fmt(totals.test), "min"), "test packs and plans, not sales"),
        totals.promo ? stat("Promo", unit(fmt(totals.promo), "min"), "promo codes and rewards, not sales") : null,
        stat("Given free", unit(fmt(totals.free), "min")),
        stat("Used", unit(fmt(Math.abs(totals.used)), "min")), stat("Expired", unit(fmt(Math.abs(totals.expired || 0)), "min"), "monthly, unused"),
        stat("Voided", unit(fmt(Math.abs(totals.voided)), "min"), null, totals.voided ? "alarm" : ""),
        stat("By hand", unit(`${totals.admin > 0 ? "+" : ""}${fmt(totals.admin)}`, "min"))].filter(Boolean)));
      if (report.minutes.tests_told_since && report.minutes.tests_told_since > report.since) {
        parts.push(alertBox("info", `Test purchases are told from sales since ${when(report.minutes.tests_told_since)}; earlier ones count as sold.`));
      }
      if (report.minutes.recorded_since && report.minutes.recorded_since > report.since) {
        parts.push(alertBox("info", `Balance changes are recorded since ${when(report.minutes.recorded_since)}; earlier ones are not counted.`));
      }
      const labels = periods.map((row) => row.period);
      parts.push(el("div", { class: "grid two" },
        chartCard("Minutes added", `Sold, plans, test, and given free, per ${per}, UTC`, {
          labels, shortLabel: short, suffix: " min",
          figure: unit(fmt(totals.purchase + totals.plans + totals.free), "min sold, in plans, or free in this period"),
          series: [
            { name: "Sold", cls: "s1", values: periods.map((row) => row.purchase) },
            { name: "Free", cls: "s2", values: periods.map((row) => row.free) },
            { name: "Plans", cls: "s3", values: periods.map((row) => row.plans) },
            { name: "Test", cls: "s4", values: periods.map((row) => row.test) },
          ],
        }),
        chartCard("Minutes used", `By transcriptions, per ${per}`, {
          labels, shortLabel: short, suffix: " min",
          figure: unit(fmt(Math.abs(totals.used)), "min in this period"),
          series: [{ name: "Used", cls: "s1", values: periods.map((row) => Math.abs(row.used)) }],
        })));
    } else {
      parts.push(alertBox("info", "Billing is off, so there are no minutes to report."));
    }
    const jobLabels = [...new Set(report.jobs.periods.map((row) => row.period))].sort();
    const jobsFor = (backend) => jobLabels.map((label) => {
      const row = report.jobs.periods.find((one) => one.period === label && one.backend === backend);
      return row ? row.jobs : 0;
    });
    const completed = report.jobs.periods.reduce((sum, row) => sum + row.jobs, 0);
    const hours = report.jobs.remote_seconds / 3600;
    const cost = () => {
      const perHour = Number.parseFloat(price.value);
      return Number.isFinite(perHour) && perHour >= 0 ? `≈ ${(hours * perHour).toFixed(2)}` : "–";
    };
    const costValue = el("span", { text: cost() });
    price.oninput = () => { costValue.textContent = cost(); };
    parts.push(el("div", { class: "grid two" },
      chartCard("Completed jobs", `Per ${per} and backend; records are kept for ${span(report.jobs.records_kept_seconds)}`, {
        labels: jobLabels, shortLabel: short, figure: unit(fmt(completed), "jobs"),
        series: [{ name: "Local", cls: "s1", values: jobsFor("local") }, { name: "Remote", cls: "s2", values: jobsFor("remote") }],
      }),
      iconCard("cloud", "violet", "Remote GPU time", "From start to finish, including the download, so it overstates billed GPU time",
        el("div", { class: "stats" }, stat("Hours", hours.toFixed(1)), stat("Estimated cost", costValue, "at your price per hour")),
        field("Your price per GPU hour", price))));
    if (report.negative_balances) {
      const negative = report.negative_balances;
      parts.push(el("h2", { class: "section-title" }, "Negative balances", el("small", { text: "a refunded purchase's minutes were already used" })),
        el("section", { class: "card" },
          negative.count ? el("p", { class: "secondary pw-field", text: `${plural(negative.count, "user owes", "users owe")} ${fmt(negative.owed_minutes)} minutes` }) : null,
          table([{ label: "Account", render: (row) => row.email || row.user_id }, { label: "Minutes", num: true, render: (row) => fmt(row.minutes) }],
            negative.users, { onRow: (row) => openUser(row.user_id), empty: "No user owes minutes", emptyIcon: "users" }),
          report.voided_synced_at ? el("p", { class: "pw-hint", text: `Voided purchases last read from Google Play ${ago(report.voided_synced_at)}` }) : null));
    }
    fill(results, parts);
  };
  fill(main,
    head("Billing", "Whether the price per minute covers the GPU time; all times UTC"),
    el("div", { class: "toolbar" },
      segmented([["day", "Per day"], ["month", "Per month"]], "day", (value) => { settings.per = value; load(); }),
      segmented([["7d", "7 days"], ["30d", "30 days"], ["90d", "90 days"], ["365d", "1 year"]], "30d", (value) => { settings.since = value; load(); })),
    results);
  load();
}

// --- Limits ------------------------------------------------------------------------------------

async function limitsView() {
  const subtitle = "Temporary controls; they never stop running or queued jobs";
  fill(main, head("Limits", subtitle), skeleton("dashboard"));
  let data;
  try {
    [data] = await Promise.all([api("/api/limits"), loadStatus().catch(() => null)]);
  } catch (error) {
    fill(main, head("Limits", subtitle), errorBox(error));
    return;
  }
  const lasting = (expires) => (expires ? `for ${span(expires)} more` : "until removed");
  const paused = data.paused, links = data.links_off, perUser = data.per_user_limit;
  const messageDialog = (action, title, defaultText) => {
    const message = input({ maxlength: "200", placeholder: defaultText });
    const duration = select(DURATIONS, "1h");
    const modal = openModal({ title });
    modal.body.append(field("What users are told", message, "Leave empty for the default message"), field("For", duration));
    modal.foot.append(el("button", { type: "button", class: "btn", text: "Cancel", onclick: modal.close }),
      el("button", { type: "button", class: "btn gold", text: "Next", onclick: () => {
        modal.close();
        change(action, { message: message.value || null, for: duration.value || null }, { title });
      } }));
  };
  const perUserDialog = () => {
    const limit = input({ type: "number", min: "1", step: "1", inputmode: "numeric", placeholder: String(data.configured_per_user_limit) });
    const duration = select(DURATIONS, "6h");
    const modal = openModal({ title: "Per-user job limit" });
    modal.body.append(field("Jobs in progress per user", limit), field("For", duration));
    modal.foot.append(el("button", { type: "button", class: "btn", text: "Cancel", onclick: modal.close }),
      el("button", { type: "button", class: "btn gold", text: "Next", onclick: () => {
        modal.close();
        change("limits.per_user", { limit: Number.parseInt(limit.value, 10), for: duration.value || null }, { title: "Change the per-user limit" });
      } }));
  };
  const action = (name, text, color, onclick) => (canChange(name) ? qbtn(text, color, onclick) : null);
  const state = (on, offText, onText, detail) => el("div", {}, on ? badge(onText, "warn") : badge(offText, "good"),
    detail ? el("p", { class: "secondary pw-hint", text: detail }) : null);
  fill(main,
    head("Limits", canChange("limits.pause") ? subtitle : "Read-only here; change limits on the server: python scripts/admin.py limits"),
    el("div", { class: "grid three" },
      iconCard("jobs", paused ? "red" : "green", "Submissions", "New transcriptions",
        state(paused, "accepted", "paused", paused ? `${lasting(paused.expires_in)}: ${paused.message}` : null),
        el("div", { class: "btn-row" },
          paused ? action("limits.resume", "Resume", "c-green", () => change("limits.resume", {}, { title: "Accept new transcriptions" }))
            : action("limits.pause", "Pause", "c-red", () => messageDialog("limits.pause", "Pause new transcriptions", "New transcriptions are paused; try again later")))),
      iconCard("video", links ? "red" : "green", "Video links", "Uploads are accepted either way",
        state(links, "accepted", "off", links ? `${lasting(links.expires_in)}: ${links.message}` : null),
        el("div", { class: "btn-row" },
          links ? action("limits.links_on", "Turn on", "c-green", () => change("limits.links_on", {}, { title: "Accept video links" }))
            : action("limits.links_off", "Turn off", "c-red", () => messageDialog("limits.links_off", "Turn video links off", "Video links are not accepted at the moment; upload the file instead")))),
      iconCard("users", perUser ? "gold" : "blue", "Per-user limit", "Jobs in progress per signed-in user",
        el("div", { class: "chart-figure" }, fmt(perUser ? perUser.limit : data.configured_per_user_limit),
          el("small", { text: perUser ? `${lasting(perUser.expires_in)} · setting is ${data.configured_per_user_limit}` : "MAX_ACTIVE_JOBS_PER_USER" })),
        el("div", { class: "btn-row" },
          action("limits.per_user", "Change", "c-gold", perUserDialog),
          perUser ? action("limits.per_user", "Back to the setting", "c-grey", () => change("limits.per_user", { limit: null }, { title: "Per-user limit back to the setting" })) : null))),
    el("h2", { class: "section-title" }, "Video sites", el("small", { text: "a site that rate-limits the server is refused for a while" })),
    el("section", { class: "card" }, table([
      { label: "Site", key: "site" },
      { label: "State", render: (row) => (row.refused ? badge("refused", "bad") : row.recovering ? badge("recovering", "warn") : badge("accepted", "good")) },
      { label: "Until", render: (row) => (row.refused && row.refused.expires_in ? `${span(row.refused.expires_in)} more` : "–") },
      { label: "Reason", render: (row) => (row.refused && row.refused.reason) || row.last_reason || "–" },
      { label: "", render: (row) => action("limits.sites_reset", "Accept again", "c-green", () => change("limits.sites_reset", { site: row.site }, { title: `Accept ${row.site} again` })) },
    ], data.video_sites, { empty: "No site has refused the server", emptyIcon: "video" })),
    el("h2", { class: "section-title" }, "Blocked users", el("small", { text: "they never see the reason" })),
    el("section", { class: "card" }, table([
      { label: "Account", render: (row) => row.email || row.user_id },
      { label: "For", render: (row) => lasting(row.expires_in) },
      { label: "Reason", render: (row) => row.reason || "–" },
      { label: "", render: (row) => action("limits.unblock", "Unblock", "c-green", () => change("limits.unblock", { user: row.user_id }, { title: `Unblock ${row.email || row.user_id}` })) },
    ], data.blocked, { empty: "No one is blocked", emptyIcon: "shield" })));
}

// --- Devices of a home cluster (docs/cluster.md) -------------------------------------------------

const NODE_TASKS = [
  ["transcribe", "Piano jobs"],
  ["arrange", "Ensemble jobs"],
  ["dispatch", "Sending to RunPod"],
  ["check", "Link checks for the hub"],
];

// What a device's jobs run on: each GPU with its VRAM, or the processor and its RAM.
function hardwareLines(hardware) {
  const gib = (mib) => typeof mib === "number" ? `${(mib / 1024).toFixed(1)} GiB` : "?";
  if (hardware.kind === "gpu") {
    return (hardware.gpus || []).map((gpu) => [`GPU ${gpu.index}`,
      `${gpu.name || "name unknown"} · ${gib(gpu.vram_mib)} VRAM, ${gib(gpu.free_mib)} free at start · up to ${gpu.jobs} jobs`]);
  }
  return [["CPU", `${hardware.name || "name unknown"} · ${hardware.cores} cores, ${hardware.threads} for the models`
    + (hardware.ram_mib ? ` · ${gib(hardware.ram_mib)} RAM` : "")]];
}

async function nodesView() {
  const subtitle = "What each device may do; a switched-off task finishes its running jobs first";
  fill(main, head("Devices", subtitle), skeleton("dashboard"));
  let data;
  try {
    data = await api("/api/nodes");
  } catch (error) {
    fill(main, head("Devices", subtitle), errorBox(error));
    return;
  }
  const canSwitch = canChange("nodes.switch");
  const stale = (seen) => Date.now() / 1000 - seen > 45;
  const cards = data.devices.map((device) => {
    const allowed = device.tasks === null ? NODE_TASKS.map(([task]) => task) : device.tasks;
    const running = new Set(device.services.flatMap((service) => service.running));
    const offered = new Set(device.services.flatMap((service) => service.offered));
    const live = device.services.some((service) => !stale(service.seen));
    const color = !device.enabled ? "grey" : live ? "green" : "red";
    const state = !device.enabled ? badge("switched off", "warn") : live ? badge("running", "good") : badge("not running", "bad");
    // Every task, so each can be turned on or off; what a device cannot do shows so.
    const rows = NODE_TASKS.map(([task, title]) => ({
      task, title, allowed: allowed.includes(task), running: running.has(task), offered: offered.has(task),
    }));
    const problems = device.services.filter((service) => service.problem || (service.code && !service.same_code));
    const hardware = device.services.map((service) => service.hardware).find((item) => item && item.kind) || null;
    // Places on the models, which piano and ensemble jobs share (hardware.arrangements: it takes ensemble jobs).
    const places = (task) => !hardware || !["transcribe", "arrange"].includes(task) ? null
      : task === "arrange" && !hardware.arrangements ? null : hardware.places;
    const card = iconCard("limits", color, device.node, device.address ? `public address ${device.address}` + (device.shares_address_with.length
      ? `, shared with ${device.shares_address_with.join(", ")}: video sites limit them together` : "")
      : "public address not learned yet",
      el("div", { class: "btn-row" }, state,
        canSwitch ? qbtn(device.enabled ? "Switch off" : "Switch on", device.enabled ? "c-red" : "c-green",
          () => change("nodes.switch", { node: device.node, on: !device.enabled },
            { title: `${device.enabled ? "Switch off" : "Switch on"} ${device.node}`, after: () => open("nodes") })) : null),
      // A line per task: what it is, its state, and its switch.
      el("ul", { class: "task-list" }, rows.map((row) => {
        // The hub checks links itself; nodes check them for it while a site refuses its address.
        const own = device.node === "hub" && row.task === "check";
        const state = own ? badge("always on", "good") : row.running ? badge("running", "good")
          : !row.allowed ? badge("off", "warn") : !row.offered ? badge("not on this device", "warn") : badge("idle");
        const button = own || !canChange("nodes.task") ? null
          : qbtn(row.allowed ? "Turn off" : "Turn on", row.allowed ? "c-grey" : "c-green",
            () => change("nodes.task", { node: device.node, task: row.task, allowed: !row.allowed },
              { title: `Turn ${row.title.toLowerCase()} ${row.allowed ? "off" : "on"} on ${device.node}`, after: () => open("nodes") }));
        const count = places(row.task);
        return el("li", {}, el("span", { class: "task-name" }, row.title,
          count ? el("small", { class: "secondary", text: ` · ${count} at once` }) : null), state, button || el("span"));
      })),
      hardware ? el("dl", { class: "hardware" }, hardwareLines(hardware).flatMap(([label, text]) => [
        el("dt", { text: label }), el("dd", { text })])) : null,
      hardware && hardware.arrangements ? el("p", { class: "secondary hardware-note",
        text: `Piano and ensemble jobs share the ${hardware.places} places`
          + (hardware.limited_by ? `, fewer than fit in VRAM because of ${hardware.limited_by}` : "")
          + "; a place is free again once a job's model step ends." }) : null,
      problems.length ? alertBox("warn",
        problems.map((service) => service.problem || `${service.service} runs other code than the hub; update it`).join(" · ")) : null,
      // Removing takes its password and keys, which only the hub's command line holds.
      device.node === "hub" ? null : el("details", { class: "opt" },
        el("summary", {}, el("span", { text: "Remove this device" })),
        el("div", { class: "opt-body" },
          el("p", { class: "secondary", text: "Run this on the hub. Its password and keys stop working at once, its running jobs continue on other devices, and it leaves this list. To only pause it, switch it off above." }),
          el("pre", { class: "code", text: `python scripts/admin.py nodes revoke ${device.node}` }))));
    card.classList.add("node-card");
    return card;
  });
  fill(main,
    head("Devices", canSwitch ? subtitle : "Read-only here; switch devices on the server: python scripts/admin.py nodes"),
    el("div", { class: "grid two" }, ...cards));
}

// --- Formatted text --------------------------------------------------------------------------------
// The announcement formatting, parsed exactly as app/announcements.py does
// (parse_markup); a test runs both on the same texts. Only the server's
// result is published: the review step shows it.

const MARKUP_ESCAPABLE = "\\*[]()#-_`~";
const LINK_AT = /\[([^\[\]\n]+)\]\(([^()\s]+)\)/y;
const HEADING_LINE = /^(#{1,2}) (.*)$/s;
const BULLET_LINE = /^([-*]) (.*)$/s;
const NUMBER_LINE = /^([0-9]{1,3})[.)] (.*)$/s;

function markupInline(text, links = true) {
  const tokens = [];
  let buffer = "";
  const flush = () => { if (buffer) { tokens.push({ text: buffer }); buffer = ""; } };
  let index = 0;
  while (index < text.length) {
    const character = text[index];
    if (character === "\\" && index + 1 < text.length && MARKUP_ESCAPABLE.includes(text[index + 1])) {
      buffer += text[index + 1];
      index += 2;
      continue;
    }
    if (character === "*") {
      flush();
      const marker = text.startsWith("**", index) ? "**" : "*";
      tokens.push({ marker });
      index += marker.length;
      continue;
    }
    if (character === "[" && links) {
      LINK_AT.lastIndex = index;
      const match = LINK_AT.exec(text);
      if (match) {
        flush();
        tokens.push({ label: match[1], url: match[2] });
        index += match[0].length;
        continue;
      }
    }
    buffer += character;
    index += 1;
  }
  flush();
  for (const marker of ["**", "*"]) {
    const found = tokens.filter((token) => token.marker === marker);
    if (found.length % 2) {
      const last = found[found.length - 1];
      delete last.marker;
      last.text = marker;
    }
  }
  const spans = [];
  const add = (piece, bold, italic, link) => {
    if (!piece) return;
    const last = spans[spans.length - 1];
    if (last && last.bold === bold && last.italic === italic && last.link === link) last.text += piece;
    else spans.push({ text: piece, bold, italic, link });
  };
  let bold = false, italic = false;
  for (const token of tokens) {
    if (token.marker === "**") bold = !bold;
    else if (token.marker === "*") italic = !italic;
    else if (token.url !== undefined) {
      for (const span of markupInline(token.label, false)) add(span.text, span.bold || bold, span.italic || italic, token.url);
    } else add(token.text, bold, italic, null);
  }
  return spans;
}

function parseMarkup(text) {
  const blocks = [];
  const paragraph = [];
  let list = null;
  const endParagraph = () => {
    if (!paragraph.length) return;
    const spans = markupInline(paragraph.join("\n"));
    if (spans.length) blocks.push({ type: "paragraph", spans });
    paragraph.length = 0;
  };
  for (const raw of text.replace(/\r\n/g, "\n").split("\n")) {
    const line = raw.trim();
    if (!line) { endParagraph(); list = null; continue; }
    const heading = HEADING_LINE.exec(line);
    if (heading) {
      endParagraph();
      list = null;
      const spans = markupInline(heading[2].trim());
      if (spans.length) blocks.push({ type: "heading", level: heading[1].length, spans });
      continue;
    }
    const number = NUMBER_LINE.exec(line);
    const item = number || BULLET_LINE.exec(line);
    if (item) {
      endParagraph();
      const ordered = number !== null;
      if (list === null || list.ordered !== ordered) {
        list = { type: "list", ordered, start: number ? Number.parseInt(number[1], 10) : 1, items: [] };
        blocks.push(list);
      }
      list.items.push(markupInline(item[2].trim()));
      continue;
    }
    list = null;
    paragraph.push(line);
  }
  endParagraph();
  return blocks;
}
// --- End of formatted text ---------------------------------------------------------------------------

// Draws blocks with DOM nodes only. A link that is not https is shown, not linked.
function renderSpans(spans) {
  return spans.map((span) => {
    let node = document.createTextNode(span.text);
    if (span.italic) node = el("em", {}, node);
    if (span.bold) node = el("strong", {}, node);
    if (span.link) {
      node = /^https:\/\/[^\s]+$/.test(span.link)
        ? el("a", { href: span.link, target: "_blank", rel: "noreferrer noopener", title: span.link }, node)
        : el("span", { class: "bad-link", title: "Links must use https" }, node);
    }
    return node;
  });
}

function renderBlocks(blocks) {
  return el("div", { class: "rich" }, blocks.map((block) => {
    if (block.type === "heading") return el(block.level === 1 ? "h3" : "h4", {}, renderSpans(block.spans));
    if (block.type === "list") {
      return el(block.ordered ? "ol" : "ul", block.ordered && block.start !== 1 ? { start: String(block.start) } : {},
        block.items.map((spans) => el("li", {}, renderSpans(spans))));
    }
    return el("p", {}, renderSpans(block.spans));
  }));
}

// --- The editor ----------------------------------------------------------------------------------------
// A text area with the formatting written as text, so what is published is
// always visible and nothing is hidden in markup, and a live preview. Every
// change goes through insertText, so Ctrl+Z undoes it like typing.

const MOD = /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘" : "Ctrl";
const EDITOR_SHORTCUTS = [
  [`${MOD}+B`, "Bold"], [`${MOD}+I`, "Italic"], [`${MOD}+K`, "Link; paste a link over selected text to the same effect"],
  [`${MOD}+Alt+1`, "Heading"], [`${MOD}+Alt+2`, "Subheading"], [`${MOD}+Alt+0`, "Normal text"],
  [`${MOD}+Shift+8`, "Bulleted list"], [`${MOD}+Shift+7`, "Numbered list"],
  ["Enter", "In a list: the next item; on an empty item: ends the list"], ["Shift+Enter", "A line break, not a new item"],
  [`${MOD}+Shift+F`, "Full screen; Esc leaves it"], [`${MOD}+/`, "These shortcuts"],
];
const LINE_PREFIX = /^(#{1,2} |[-*] |[0-9]{1,3}[.)] )/;

function insertText(area, text, selectFrom, selectTo) {
  const start = area.selectionStart;
  area.focus();
  let done = false;
  try { done = text !== "" && document.execCommand("insertText", false, text); } catch { done = false; }
  if (!done) {
    area.setRangeText(text, area.selectionStart, area.selectionEnd, "end");
    area.dispatchEvent(new Event("input", { bubbles: true }));
  }
  if (selectFrom !== undefined) area.setSelectionRange(start + selectFrom, start + (selectTo ?? selectFrom));
}

function deleteSelection(area) {
  area.focus();
  let done = false;
  try { done = document.execCommand("delete"); } catch { done = false; }
  if (!done) {
    area.setRangeText("", area.selectionStart, area.selectionEnd, "end");
    area.dispatchEvent(new Event("input", { bubbles: true }));
  }
}

function starsAround(value, start, end) {
  let before = 0, after = 0;
  while (before < 3 && value[start - before - 1] === "*") before += 1;
  while (after < 3 && value[end + after] === "*") after += 1;
  return [before, after];
}

function toggleWrap(area, marker) {
  const value = area.value;
  let start = area.selectionStart, end = area.selectionEnd;
  // A double-click also selects the space after a word.
  while (end > start && /\s/.test(value[end - 1])) end -= 1;
  while (start < end && /\s/.test(value[start])) start += 1;
  const size = marker.length;
  const [before, after] = starsAround(value, start, end);
  const wrapped = size === 2 ? before >= 2 && after >= 2 : (before === 1 || before === 3) && (after === 1 || after === 3);
  const selected = value.slice(start, end);
  if (wrapped) {
    area.setSelectionRange(start - size, end + size);
    if (selected) insertText(area, selected, 0, selected.length);
    else deleteSelection(area);
    return;
  }
  area.setSelectionRange(start, end);
  insertText(area, `${marker}${selected}${marker}`, size, size + selected.length);
}

function makeLink(area, url = null) {
  const value = area.value;
  const start = area.selectionStart, end = area.selectionEnd;
  const selected = value.slice(start, end).trim();
  if (url) {
    insertText(area, `[${selected}](${url})`, 1, 1 + selected.length);
  } else if (/^https:\/\/\S+$/.test(selected)) {
    insertText(area, `[link text](${selected})`, 1, 10);
  } else {
    const label = selected || "link text";
    // The address is selected, ready to be typed or pasted.
    insertText(area, `[${label}](url)`, label.length + 3, label.length + 6);
  }
}

function selectLines(area) {
  const value = area.value;
  const start = value.lastIndexOf("\n", area.selectionStart - 1) + 1;
  let end = value.indexOf("\n", area.selectionEnd - (area.selectionEnd > area.selectionStart && value[area.selectionEnd - 1] === "\n" ? 1 : 0));
  if (end === -1) end = value.length;
  area.setSelectionRange(start, end);
  return value.slice(start, end).split("\n");
}

// prefix(index) gives each line its prefix; "" makes normal text. Applying
// the prefix all lines have already removes it.
function toggleLines(area, prefix, kind) {
  const lines = selectLines(area);
  const pattern = { heading1: /^# /, heading2: /^## /, bullet: /^[-*] /, number: /^[0-9]{1,3}[.)] / }[kind];
  const all = pattern && lines.every((line) => !line.trim() || pattern.test(line));
  const result = lines.map((line, index) => {
    const bare = line.replace(LINE_PREFIX, "");
    if (!line.trim()) return line;
    return all ? bare : `${prefix(index)}${bare}`;
  }).join("\n");
  insertText(area, result, result.length);
}

function continueList(area, event) {
  const value = area.value;
  const start = area.selectionStart;
  if (start !== area.selectionEnd) return;
  const lineStart = value.lastIndexOf("\n", start - 1) + 1;
  const line = value.slice(lineStart, start);
  const bullet = /^(\s*)([-*]) (.*)$/.exec(line);
  const number = /^(\s*)([0-9]{1,3})([.)]) (.*)$/.exec(line);
  if (!bullet && !number) return;
  event.preventDefault();
  const content = bullet ? bullet[3] : number[4];
  if (!content.trim()) {
    // Enter on an empty item ends the list.
    area.setSelectionRange(lineStart, start);
    insertText(area, "\n", 1);
    return;
  }
  const next = bullet ? `${bullet[1]}${bullet[2]} ` : `${number[1]}${Number.parseInt(number[2], 10) + 1}${number[3]} `;
  insertText(area, `\n${next}`, next.length + 1);
}

function markupEditor({ value = "", maxLength = 2000, rows = 8, label = "Text", onInput = null }) {
  const area = el("textarea", { class: "pw-input editor-area", rows: String(rows), maxlength: String(maxLength), spellcheck: "true", "aria-label": label });
  area.value = value;
  const preview = el("div", { class: "editor-preview", "aria-label": "Preview" });
  const counter = el("span", { class: "editor-count" });
  const help = el("div", { class: "editor-help", hidden: true },
    el("strong", { text: "Shortcuts" }),
    el("dl", {}, EDITOR_SHORTCUTS.map(([keys, what]) => [el("dt", {}, el("kbd", { text: keys })), el("dd", { text: what })])),
    el("p", { class: "pw-hint", text: "Formatting is written as text: **bold**, *italic*, [text](link), # heading, - item, 1. item. A \\ before a character shows it as typed." }));
  const wrapper = el("div", { class: "editor" });
  const update = () => {
    fill(preview, area.value.trim() ? renderBlocks(parseMarkup(area.value)) : el("p", { class: "pw-hint", text: "The preview appears here" }));
    counter.textContent = `${fmt(area.value.length)} / ${fmt(maxLength)}`;
    counter.className = `editor-count ${area.value.length > maxLength * 0.9 ? "near" : ""}`;
  };
  const full = (on = !wrapper.classList.contains("full")) => {
    wrapper.classList.toggle("full", on);
    fullButton.setAttribute("aria-pressed", String(on));
    area.focus();
  };
  const actions = {
    bold: () => toggleWrap(area, "**"),
    italic: () => toggleWrap(area, "*"),
    link: () => makeLink(area),
    heading1: () => toggleLines(area, () => "# ", "heading1"),
    heading2: () => toggleLines(area, () => "## ", "heading2"),
    normal: () => toggleLines(area, () => "", null),
    bullet: () => toggleLines(area, () => "- ", "bullet"),
    number: () => toggleLines(area, (index) => `${index + 1}. `, "number"),
    help: () => { help.hidden = !help.hidden; },
  };
  const tool = (name, text, title, extra = {}) => {
    const button = el("button", { type: "button", class: `editor-tool ${extra.class || ""}`, title, "aria-label": title, text });
    // Keeps the selection in the text while the mouse is down.
    button.addEventListener("mousedown", (event) => event.preventDefault());
    button.addEventListener("click", () => (name === "full" ? full() : actions[name]()));
    return button;
  };
  const fullButton = tool("full", "⛶", `Full screen (${MOD}+Shift+F)`);
  const bar = el("div", { class: "editor-bar", role: "toolbar", "aria-label": "Formatting" },
    tool("bold", "B", `Bold (${MOD}+B)`, { class: "bold" }),
    tool("italic", "I", `Italic (${MOD}+I)`, { class: "italic" }),
    tool("link", "Link", `Link (${MOD}+K)`),
    el("span", { class: "editor-sep" }),
    tool("heading1", "H1", `Heading (${MOD}+Alt+1)`),
    tool("heading2", "H2", `Subheading (${MOD}+Alt+2)`),
    tool("bullet", "• List", `Bulleted list (${MOD}+Shift+8)`),
    tool("number", "1. List", `Numbered list (${MOD}+Shift+7)`),
    el("span", { class: "editor-sep" }),
    tool("help", "?", `Shortcuts (${MOD}+/)`),
    fullButton,
    counter);
  area.addEventListener("input", () => { update(); if (onInput) onInput(); });
  area.addEventListener("keydown", (event) => {
    if (event.isComposing) return;
    const mod = event.ctrlKey || event.metaKey;
    let action = null;
    if (mod && !event.shiftKey && !event.altKey) action = { KeyB: "bold", KeyI: "italic", KeyK: "link", Slash: "help" }[event.code];
    else if (mod && event.altKey && !event.shiftKey) action = { Digit1: "heading1", Digit2: "heading2", Digit0: "normal" }[event.code];
    else if (mod && event.shiftKey && !event.altKey) action = { Digit8: "bullet", Digit7: "number", KeyF: "full" }[event.code];
    if (action) {
      event.preventDefault();
      if (action === "full") full();
      else actions[action]();
      return;
    }
    if (event.key === "Escape" && wrapper.classList.contains("full")) {
      // Leaves full screen; the dialog stays open.
      event.preventDefault();
      event.stopPropagation();
      full(false);
      return;
    }
    if (event.key === "Enter" && !event.shiftKey && !mod && !event.altKey) continueList(area, event);
  });
  area.addEventListener("paste", (event) => {
    const pasted = (event.clipboardData && event.clipboardData.getData("text/plain") || "").trim();
    if (area.selectionStart !== area.selectionEnd && /^https:\/\/\S+$/.test(pasted)) {
      // A link pasted over text links that text.
      event.preventDefault();
      makeLink(area, pasted);
    }
  });
  append(wrapper, [bar, help, el("div", { class: "editor-panes" }, area, preview)]);
  update();
  return { node: wrapper, get value() { return area.value; } };
}

// The unsent announcement, kept in this browser only, so closing the dialog
// by mistake loses nothing. Announcements are public text, so keeping one
// here exposes nothing.
const DRAFT_KEY = "announcement-draft";

function readDraft() {
  try { return JSON.parse(localStorage.getItem(DRAFT_KEY) || "null"); } catch { return null; }
}

function writeDraft(draft) {
  try {
    if (draft) localStorage.setItem(DRAFT_KEY, JSON.stringify(draft));
    else localStorage.removeItem(DRAFT_KEY);
  } catch {
    // Without storage there is no draft; nothing else changes.
  }
}

// --- Announcements ---------------------------------------------------------------------------------
// What the apps show. Texts are plain text everywhere: here they are only
// ever set as textContent, and apps must do the same.

const SEVERITY_KIND = { info: "info", warning: "warn", critical: "bad" };
const STATE_KIND = { active: "good", scheduled: "info", ended: "quiet", invalid: "bad" };
const STARTS = [["", "now"], ["1h", "in 1 hour"], ["6h", "in 6 hours"], ["1d", "in 1 day"], ["7d", "in 7 days"]];
const LASTS = [["", "until ended"], ["1d", "1 day"], ["7d", "7 days"], ["30d", "30 days"], ["90d", "90 days"]];

// How a build bills and where it updates from; apps that do not say are
// Google Play builds. Like audience() in app/admin/announce.py.
const BILLING = [["google_play", "Google Play"], ["stripe", "Stripe"]];
const UPDATES = [["google_play", "Google Play"], ["github", "GitHub"]];
const BUILD_NAMES = { google_play: "Google Play", stripe: "Stripe", github: "GitHub" };

function buildsText(billing, updates) {
  return [
    billing && billing.length ? `billing by ${billing.map((name) => BUILD_NAMES[name] || name).join(" or ")}` : null,
    updates && updates.length ? `updates from ${updates.map((name) => BUILD_NAMES[name] || name).join(" or ")}` : null,
  ].filter(Boolean);
}

function audienceText(item) {
  const platforms = item.platforms && item.platforms.length ? item.platforms.join(", ") : "every platform";
  const low = item.min_version, high = item.max_version;
  const versions = low !== null && high !== null ? `versions ${low} to ${high}`
    : low !== null ? `versions ${low} and later` : high !== null ? `versions ${high} and earlier` : "every version";
  return [platforms, ...buildsText(item.billing, item.updates), versions].join(", ");
}

// Checkboxes, one per option; none checked means every build.
function checkGroup(label, options, chosen = []) {
  const boxes = options.map(([value, text]) => {
    const box = el("input", { type: "checkbox", value, checked: chosen.includes(value) });
    return { value, box, node: el("label", { class: "pw-check" }, box, text) };
  });
  return {
    node: el("div", { class: "pw-field check-field", role: "group", "aria-label": label },
      el("span", { class: "pw-label", text: label }),
      el("div", { class: "check-row" }, boxes.map((entry) => entry.node)),
      el("span", { class: "pw-hint", text: "None checked: every build" })),
    values: () => boxes.filter((entry) => entry.box.checked).map((entry) => entry.value),
  };
}

function windowText(item) {
  const start = item.starts_at * 1000 <= Date.now() ? "now" : when(item.starts_at);
  return `from ${start}, ${item.ends_at ? `to ${when(item.ends_at)}` : "until ended"}`;
}

function announcementText(title, blocks) {
  return el("div", { class: "announce-text" }, el("strong", { text: title }), renderBlocks(blocks));
}

function endAnnouncement(id) {
  change("announce.end", { id }, { title: `End ${id}`, after: () => open("announcements") });
}

// One line of text from blocks, for a row's excerpt.
function excerpt(blocks) {
  return blocks.map((block) => (block.type === "list" ? block.items : [block.spans])
    .map((spans) => spans.map((span) => span.text).join("")).join(" · ")).join("  ").replace(/\s+/g, " ").trim();
}

function untilText(item) {
  if (item.state === "scheduled") return `starts ${when(item.starts_at)}`;
  if (item.state === "ended") return `ended ${when(item.ends_at)}`;
  return item.ends_at ? `until ${when(item.ends_at)}` : "until ended";
}

// A row per announcement: what it says and who sees it at a glance, the
// whole text and the details when opened.
function announcementRow(item) {
  if (item.state === "invalid") {
    return el("article", { class: "ann-row sev-critical" },
      el("div", { class: "ann-main static" },
        el("span", { class: "ann-title" }, el("strong", { text: item.id })),
        el("span", { class: "ann-excerpt", text: "Not valid, so apps do not get it. End it, or publish it again from the command line." })),
      el("div", { class: "ann-side" }, badge("invalid", "bad"),
        canChange("announce.end") ? qbtn("End", "c-red", () => endAnnouncement(item.id)) : null));
  }
  const english = item.texts.en;
  const blocks = parseMarkup(english.body);
  const others = Object.keys(item.texts).filter((language) => language !== "en");
  const everyone = !item.platforms.length && !(item.billing || []).length && !(item.updates || []).length
    && item.min_version === null && item.max_version === null;
  const tags = [
    everyone ? "everyone" : audienceText(item),
    untilText(item),
    item.dismissible ? null : "cannot be hidden",
    item.link_url ? "link" : null,
    others.length ? ["en", ...others].join(" · ") : null,
  ].filter(Boolean);
  const details = el("div", { class: "ann-details", hidden: true },
    el("div", { class: "ann-text" }, renderBlocks(blocks)),
    facts([
      ["ID", el("span", { class: "mono", text: item.id })],
      ["Who", audienceText(item)],
      ["When", windowText(item)],
      ["Link", item.link_url ? `${english.link_label || "Open"} → ${item.link_url}` : null],
      ["Other languages", others.length ? others.join(", ") : null],
      ["Users can hide it", item.dismissible ? "yes" : "no"],
      ["Added", `${when(item.created_at)} by ${item.created_by}`],
    ]));
  const toggle = el("button", { type: "button", class: "ann-main", "aria-expanded": "false" },
    el("span", { class: "ann-title" }, el("strong", { text: english.title })),
    el("span", { class: "ann-excerpt", text: excerpt(blocks) }),
    el("span", { class: "ann-tags" }, tags.map((tag) => el("span", { class: "ann-tag", text: tag }))));
  toggle.addEventListener("click", () => {
    details.hidden = !details.hidden;
    toggle.setAttribute("aria-expanded", String(!details.hidden));
  });
  const live = item.state !== "ended";
  return el("article", { class: `ann-row sev-${item.severity}` },
    toggle,
    el("div", { class: "ann-side" },
      badge(item.severity, SEVERITY_KIND[item.severity]),
      item.state === "scheduled" ? badge("scheduled", "info") : null,
      canChange("announce.add") ? qbtn(live ? "Edit" : "Publish again", "c-gold", () => composer(formOf(item), true)) : null,
      live && canChange("announce.end") ? qbtn("End", "c-red", () => endAnnouncement(item.id)) : null),
    details);
}

// A collapsed part of the form; its summary says what is chosen in it.
function section(title, open = false) {
  const summary = el("small");
  const body = el("div", { class: "opt-body" });
  const node = el("details", { class: "opt", open }, el("summary", {}, el("span", { text: title }), summary), body);
  return { node, body, summarize: (text) => { summary.textContent = text; } };
}

const SEVERITY_HINT = { info: "A note users may hide", warning: "A banner", critical: "Shown before anything else" };

function translationRow(rows, text = {}, onInput = null) {
  const language = input({ maxlength: "12", placeholder: "pl", value: text.language || "", "aria-label": "Language code" });
  const title = input({ maxlength: "120", placeholder: "Title", value: text.title || "", "aria-label": "Title" });
  const body = markupEditor({ value: text.body || "", rows: 5, label: "Text", onInput });
  const label = input({ maxlength: "60", placeholder: "Link button text", value: text.link_label || "", "aria-label": "Link button text" });
  const read = () => ({ language: language.value.trim().toLowerCase(), title: title.value, body: body.value, link_label: label.value.trim() || null });
  const remove = el("button", { type: "button", class: "modal-close", title: "Remove this language", "aria-label": "Remove this language", text: "×" });
  const row = el("div", { class: "translation" },
    el("div", { class: "translation-head" }, language, title, remove), body.node, label);
  remove.addEventListener("click", () => {
    row.remove();
    rows.splice(rows.indexOf(read), 1);
    if (onInput) onInput();
  });
  rows.push(read);
  return row;
}

function formOf(item) {
  const english = item.texts.en;
  return {
    id: item.id, severity: item.severity, title: english.title, body: english.body, link: item.link_url || "",
    linkLabel: english.link_label || "", platforms: item.platforms.join(", "), billing: item.billing || [], updates: item.updates || [],
    minVersion: item.min_version === null ? "" : String(item.min_version), maxVersion: item.max_version === null ? "" : String(item.max_version),
    dismissible: item.dismissible ? "yes" : "no",
    translations: Object.entries(item.texts).filter(([language]) => language !== "en").map(([language, text]) => ({ language, ...text })),
  };
}

// Writes a new announcement, or, with replacing, one replacing the
// announcement with form.id. form fills it in: from an announcement, or
// from the draft. Only what every announcement needs is in sight; the
// rest is folded, with what is chosen in its summary.
function composer(form = {}, replacing = false) {
  const modal = openModal({ title: replacing ? `Edit ${form.id}` : "New announcement", wide: true });
  let severity = form.severity || "info";
  const severityHint = el("span", { class: "pw-hint", text: SEVERITY_HINT[severity] });
  const title = input({ maxlength: "120", placeholder: "Title", value: form.title || "", class: "pw-input title-input", "aria-label": "Title" });
  const id = input({ maxlength: "64", placeholder: "Made from the title", value: form.id || "", disabled: replacing });
  const link = input({ maxlength: "500", placeholder: "An https link", value: form.link || "" });
  const linkLabel = input({ maxlength: "60", placeholder: "Open", value: form.linkLabel || "" });
  const platforms = input({ maxlength: "200", placeholder: "All platforms, e.g. android", value: form.platforms || "" });
  const minVersion = input({ type: "number", min: "0", step: "1", inputmode: "numeric", placeholder: "Any", value: form.minVersion || "", class: "pw-input no-spin" });
  const maxVersion = input({ type: "number", min: "0", step: "1", inputmode: "numeric", placeholder: "Any", value: form.maxVersion || "", class: "pw-input no-spin" });
  const billing = checkGroup("Billing", BILLING, form.billing || []);
  const updates = checkGroup("Updates", UPDATES, form.updates || []);
  const starts = select(STARTS, form.starts || "");
  const lasts = select(LASTS, form.lasts || "");
  const dismissible = select([["", "Yes, unless critical"], ["yes", "Yes"], ["no", "No"]], form.dismissible || "");
  const rows = [];
  const translations = el("div", { class: "translations" });
  const message = el("div");
  const saved = el("span", { class: "draft-hint" });
  let saveTimer = null;
  const snapshot = () => ({
    id: id.value, severity, title: title.value, body: body.value, link: link.value, linkLabel: linkLabel.value,
    platforms: platforms.value, billing: billing.values(), updates: updates.values(),
    minVersion: minVersion.value, maxVersion: maxVersion.value, dismissible: dismissible.value,
    starts: starts.value, lasts: lasts.value, translations: rows.map((read) => read()), replacing, savedAt: Date.now(),
  });

  const linkPart = section("Link button", Boolean(form.link));
  const audiencePart = section("Who and when", Boolean(form.platforms || form.minVersion || form.maxVersion
    || (form.billing && form.billing.length) || (form.updates && form.updates.length)));
  const languagePart = section("Other languages", Boolean(form.translations && form.translations.length));
  const summarize = () => {
    linkPart.summarize(link.value.trim() ? `${linkLabel.value.trim() || "Open"} → ${link.value.trim()}` : "none");
    const versions = minVersion.value && maxVersion.value ? `versions ${minVersion.value}–${maxVersion.value}`
      : minVersion.value ? `versions ${minVersion.value}+` : maxVersion.value ? `versions up to ${maxVersion.value}` : "";
    const who = [platforms.value.trim(), ...buildsText(billing.values(), updates.values()), versions].filter(Boolean).join(", ") || "everyone";
    const hide = dismissible.value === "no" || (dismissible.value === "" && severity === "critical") ? "cannot be hidden" : "can be hidden";
    audiencePart.summarize(`${who} · ${starts.selectedOptions[0].text}, ${lasts.selectedOptions[0].text} · ${hide}`);
    languagePart.summarize(rows.length ? rows.map((read) => read().language || "?").join(", ") : "English only");
  };
  // Every change is kept as the draft, half a second after typing stops.
  const changed = () => {
    summarize();
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => { writeDraft(snapshot()); saved.textContent = "Draft saved"; }, 500);
  };
  const body = markupEditor({ value: form.body || "", rows: 9, label: "Text", onInput: changed });
  for (const text of form.translations || []) translations.append(translationRow(rows, text, changed));

  append(linkPart.body, [el("div", { class: "filters duo" }, field("Address", link), field("Button text", linkLabel))]);
  append(audiencePart.body, [
    el("div", { class: "filters trio lead" }, field("Platforms", platforms), field("Lowest version code", minVersion), field("Highest version code", maxVersion)),
    el("div", { class: "filters duo" }, billing.node, updates.node),
    el("div", { class: "filters trio" }, field("Starts", starts), field("Lasts", lasts), field("Users can hide it", dismissible)),
    field("ID", id, "Apps remember what users hid by it. Left empty, it is made from the title, with a number added if that is taken"),
  ]);
  append(languagePart.body, [
    el("p", { class: "pw-hint", text: "Apps in a language not given here get the English text." }),
    translations,
    qbtn("+ Add a language", "c-grey", () => { translations.append(translationRow(rows, {}, changed)); changed(); }),
  ]);

  const draft = !form.id && !form.title && !form.body ? readDraft() : null;
  let draftNote = null;
  if (draft) {
    draftNote = el("div", { class: "draft-note" },
      el("span", { text: `Unsent draft${draft.title ? ` “${draft.title}”` : ""}, ${ago(draft.savedAt / 1000)}` }),
      qbtn("Continue", "c-gold", () => { modal.close(); composer(draft, Boolean(draft.replacing)); }),
      qbtn("Discard", "c-grey", () => { writeDraft(null); draftNote.remove(); }));
  }
  append(modal.body, [
    draftNote,
    replacing ? alertBox("warn", "Users who hid it will not see the change. To show it to everyone, publish a new announcement and end this one.") : null,
    el("div", { class: "compose-head" },
      segmented([["info", "Info"], ["warning", "Warning"], ["critical", "Critical"]], severity, (value) => {
        severity = value;
        severityHint.textContent = SEVERITY_HINT[severity];
        changed();
      }),
      severityHint),
    title,
    body.node,
    linkPart.node,
    audiencePart.node,
    languagePart.node,
    message,
  ]);
  modal.body.addEventListener("input", changed);
  modal.body.addEventListener("change", changed);
  summarize();
  const number = (node) => (node.value === "" ? null : Number.parseInt(node.value, 10));
  append(modal.foot, [saved,
    el("button", { type: "button", class: "btn", text: "Cancel", onclick: modal.close }),
    el("button", { type: "button", class: "btn gold", text: "Review", onclick: () => {
      const texts = { en: { title: title.value, body: body.value, link_label: linkLabel.value.trim() || null } };
      for (const read of rows) {
        const text = read();
        if (!text.language || Object.hasOwn(texts, text.language)) {
          languagePart.node.open = true;
          fill(message, alertBox("error", text.language ? `The language ${text.language} is given twice` : "Give each language a code"));
          return;
        }
        texts[text.language] = { title: text.title, body: text.body, link_label: text.link_label };
      }
      const args = {
        // Empty: the server makes one from the title.
        id: replacing ? form.id : id.value.trim() || null,
        severity,
        texts,
        link_url: link.value.trim() || null,
        platforms: platforms.value.split(",").map((name) => name.trim().toLowerCase()).filter(Boolean),
        billing: billing.values(),
        updates: updates.values(),
        min_version: number(minVersion),
        max_version: number(maxVersion),
        start: starts.value || null,
        for: lasts.value || null,
        dismissible: dismissible.value === "" ? null : dismissible.value === "yes",
        replace: replacing,
      };
      clearTimeout(saveTimer);
      const kept = snapshot();
      writeDraft(kept);
      modal.close();
      change("announce.add", args, {
        title: replacing ? `Save ${form.id}` : "Publish an announcement",
        after: () => { writeDraft(null); open("announcements"); },
        back: () => composer(kept, replacing),
      });
    } })]);
}

let announcementTab = "current";

// Current: live now or starting later. Ended: ended by hand or by time,
// kept to show what users were told. One read gives both, for the counts.
async function announcementsView() {
  const subtitle = "What the apps show, from GET /api/announcements";
  fill(main, head("Announcements", subtitle), skeleton());
  let items;
  try {
    items = await api("/api/announcements?ended=true");
  } catch (error) {
    fill(main, head("Announcements", subtitle), errorBox(error));
    return;
  }
  const ended = items.filter((item) => item.state === "ended");
  const current = items.filter((item) => item.state !== "ended");
  const shown = announcementTab === "ended" ? ended : current;
  fill(main,
    head("Announcements", canChange("announce.add") ? subtitle : "Read-only here; publish them on the server: python scripts/admin.py announce add"),
    el("div", { class: "toolbar" },
      segmented([["current", `Current ${current.length}`], ["ended", `Ended ${ended.length}`]], announcementTab, (value) => { announcementTab = value; announcementsView(); }),
      canChange("announce.add") ? qbtn("New announcement", "c-gold", () => composer()) : null),
    shown.length ? el("div", { class: "ann-list" }, shown.map(announcementRow))
      : el("section", { class: "card" }, emptyState(announcementTab === "ended" ? "No announcement has ended yet" : "Nothing is announced", "announce")));
}

// --- Developer ads -----------------------------------------------------------------------------------
// The made-up ads developers' apps show at random moments (app/developer_ads.py).
// Limits and choices as the server checks them.

const AD_LENGTHS = { product: 40, headline: 80, body: 300, cta: 24 };
const AD_MAX_IMAGES = 6;
const AD_IMAGE_BYTES = 1024 * 1024;
const AD_IMAGE_TYPES = "image/png,image/jpeg,image/webp,image/gif";
const AD_FONTS = [["random", "Random"], ["display", "Display (Commissioner)"], ["letter", "Letter (Lora)"], ["sans", "Sans"],
  ["serif", "Serif"], ["mono", "Monospace"], ["cursive", "Cursive"]];
const AD_ARTS = [["random", "Random drawing"], ["lonely_piano", "Lonely piano"], ["whole_rest", "Whole rest"], ["server_log", "Server log"],
  ["gpu_album", "GPU album"], ["statue", "Trophy"], ["metronome", "Metronome"], ["spin_class", "Maxwell spinning"],
  ["newspaper", "Newspaper"], ["coffee", "Coffee"], ["prize", "Prize: gift, confetti, coins"]];
const AD_ART_EMOJI = { random: "🎲", lonely_piano: "🎹", whole_rest: "𝄻", server_log: "🖥", gpu_album: "💿", statue: "🏆",
  metronome: "⏱", spin_class: "🐈‍⬛", newspaper: "📰", coffee: "☕", prize: "🎁" };
// Close to the app's own font for each, in this browser.
const AD_FONT_CLASS = { random: "adf-random", display: "adf-display", letter: "adf-letter", sans: "adf-sans", serif: "adf-serif",
  mono: "adf-mono", cursive: "adf-cursive" };
const AD_PALETTES = [["#3a6ff7", "#8a4dff"], ["#0f9d8a", "#46d38c"], ["#e0a800", "#ff7a00"], ["#d94848", "#8e2de2"],
  ["#1b1f2a", "#3b4660"], ["#76b82a", "#2e7d32"], ["#6f4e37", "#c08552"], ["#ff5a8a", "#ffb443"], ["#00b4d8", "#0077b6"]];

function randomOf(list) {
  return list[Math.floor(Math.random() * list.length)];
}

function adImageUrl(id) {
  return `/api/ads/images/${id}`;
}

// The ad as the app lays it out: AD badge, banner, product, headline, body, button.
// images are URLs; colors null means random, shown as a neutral banner.
function adPreview(ad, images) {
  const colors = ad.colors || ["#4a4f63", "#22252f"];
  const banner = el("div", { class: "ad-banner" });
  if (images.length) {
    const picture = el("img", { src: images[0], alt: "" });
    banner.append(picture);
    if (images.length > 1) {
      let index = 0;
      const timer = setInterval(() => {
        if (!picture.isConnected) { clearInterval(timer); return; }
        index = (index + 1) % images.length;
        picture.src = images[index];
      }, 2500);
      banner.append(el("span", { class: "ad-count", text: `${images.length} images, in turn` }));
    }
  } else {
    banner.append(el("span", { class: "ad-art", text: AD_ART_EMOJI[ad.art] || "🎲" }),
      el("span", { class: "ad-art-name", text: (AD_ARTS.find(([value]) => value === ad.art) || AD_ARTS[0])[1] }));
  }
  const preview = el("div", { class: `ad-preview ${AD_FONT_CLASS[ad.font] || ""}` },
    el("div", { class: "ad-top" }, el("span", { class: "ad-badge", text: "AD" }), el("span", { text: "Sponsored by Maxwell" }),
      el("span", { class: "ad-skip", text: "Skip ad ›" })),
    banner,
    el("div", { class: "ad-text" },
      el("small", { text: (ad.product || "Product").toUpperCase() }),
      el("strong", { text: ad.headline || "Headline" }),
      el("p", { text: ad.body || "What it says" }),
      el("span", { class: "ad-cta", text: ad.cta || "Button" })),
    ad.colors ? null : el("span", { class: "pw-hint", text: "Random colours: the app picks a pair each time" }));
  // Colours come from checked #rrggbb values, as CSS custom properties: no inline style text.
  preview.style.setProperty("--ad-a", colors[0]);
  preview.style.setProperty("--ad-b", colors[1]);
  return preview;
}

function endAd(id) {
  change("ads.end", { id }, { title: `End ${id}`, after: () => open("ads") });
}

// Asks developers' open apps to show an ad now: a stored one by its ID, or one of the app's own by its drawing.
function showAd(source, ad, name) {
  change("ads.show", { source, ad }, { title: `Show ${name} now`,
    describe: el("p", { class: "pw-hint", text: "Every developer's open app shows it within seconds, or once its song stops. One opened in the next two minutes shows it too." }),
    after: () => open("ads") });
}

// The ads built into the app: nothing to edit, but each can be shown now.
function appAdsCard(appAds) {
  return el("section", { class: "card ad-row-side" },
    el("h2", { text: "The app's own ads" }),
    el("p", { class: "pw-hint", text: canChange("ads.show") ? "Built into the app. Press one to show it now on every developer's open app." : "Built into the app." }),
    el("div", { class: "toolbar" },
      canChange("ads.show") ? qbtn("🎲 Show a random one", "c-gold", () => showAd("app", "random", "a random ad")) : null,
      appAds.map((ad) => {
        const label = `${AD_ART_EMOJI[ad.art] || ""} ${ad.product}`;
        return canChange("ads.show") ? qbtn(label, "c-blue", () => showAd("app", ad.art, ad.product)) : badge(label, "quiet");
      })));
}

function adRow(item) {
  if (item.state === "invalid") {
    return el("section", { class: "card ad-row" }, alertBox("bad", `${item.id} no longer passes the checks and is not shown; replace or end it`),
      canChange("ads.end") ? qbtn("End", "c-red", () => endAd(item.id)) : null);
  }
  const live = item.state === "shown";
  return el("section", { class: "card ad-row" },
    adPreview(item, item.images.map(adImageUrl)),
    el("div", { class: "ad-row-side" },
      el("div", {}, badge(live ? "shown" : "ended", live ? "good" : "quiet"), " ", el("span", { class: "mono", text: item.id })),
      facts([["Font", (AD_FONTS.find(([value]) => value === item.font) || [null, item.font])[1]],
        ["Banner", item.images.length ? plural(item.images.length, "image", "images") : (AD_ARTS.find(([value]) => value === item.art) || [null, item.art])[1]],
        ["Colours", item.colors ? item.colors.join(" → ") : "random"],
        ["Changed", item.updated_at ? when(item.updated_at) : "–"]]),
      el("div", { class: "toolbar" },
        canChange("ads.add") ? qbtn(live ? "Edit" : "Show again", "c-gold", () => adEditor(item, true)) : null,
        live && canChange("ads.show") ? qbtn("Show now", "c-blue", () => showAd("stored", item.id, item.product)) : null,
        live && canChange("ads.end") ? qbtn("End", "c-red", () => endAd(item.id)) : null)));
}

function readAsBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",", 2)[1]);
    reader.onerror = () => reject(new Error(`Cannot read ${file.name}`));
    reader.readAsDataURL(file);
  });
}

// A new ad, or with replacing, the ad item edited: its stored images can be
// kept or dropped, and new ones added, up to AD_MAX_IMAGES in all.
function adEditor(item = {}, replacing = false) {
  const modal = openModal({ title: replacing ? `Edit ${item.id}` : "New developer ad", wide: true });
  const state = {
    product: item.product || "", headline: item.headline || "", body: item.body || "", cta: item.cta || "",
    font: item.font || "random", art: item.art || "random", colors: item.colors || null,
    keep: [...(item.images || [])], uploads: [...(item.uploads || [])],
  };
  const preview = el("div", { class: "ad-editor-preview" });
  const images = el("div", { class: "ad-images" });
  const message = el("div");
  const textInputs = {};

  const showPreview = () => fill(preview, el("span", { class: "pw-label", text: "Preview" }),
    adPreview(state, [...state.keep.map(adImageUrl), ...state.uploads.map((upload) => upload.url)]));
  const showImages = () => {
    const total = state.keep.length + state.uploads.length;
    fill(images,
      state.keep.map((id) => el("div", { class: "ad-thumb" }, el("img", { src: adImageUrl(id), alt: "" }),
        el("button", { type: "button", class: "ad-thumb-x", "aria-label": "Remove image", text: "×", onclick: () => {
          state.keep = state.keep.filter((kept) => kept !== id); showImages(); showPreview();
        } }))),
      state.uploads.map((upload) => el("div", { class: "ad-thumb new" }, el("img", { src: upload.url, alt: "" }),
        el("button", { type: "button", class: "ad-thumb-x", "aria-label": "Remove image", text: "×", onclick: () => {
          URL.revokeObjectURL(upload.url);
          state.uploads = state.uploads.filter((other) => other !== upload); showImages(); showPreview();
        } }))),
      total < AD_MAX_IMAGES ? el("label", { class: "ad-thumb add" }, el("span", { text: "+ Add images" }), picker) : null);
  };
  const picker = el("input", { type: "file", accept: AD_IMAGE_TYPES, multiple: true, class: "ad-file" });
  picker.addEventListener("change", () => {
    const problems = [];
    for (const file of picker.files) {
      if (state.keep.length + state.uploads.length >= AD_MAX_IMAGES) { problems.push(`At most ${AD_MAX_IMAGES} images`); break; }
      if (file.size > AD_IMAGE_BYTES) { problems.push(`${file.name} is over 1 MiB`); continue; }
      if (!AD_IMAGE_TYPES.split(",").includes(file.type)) { problems.push(`${file.name} is not PNG, JPEG, WebP, or GIF`); continue; }
      state.uploads.push({ file, url: URL.createObjectURL(file) });
    }
    picker.value = "";
    fill(message, problems.length ? alertBox("warn", problems.join("; ")) : null);
    showImages();
    showPreview();
  });

  const text = (name, label, multiline = false) => {
    const control = multiline
      ? el("textarea", { class: "pw-input", rows: "4", maxlength: String(AD_LENGTHS[name]) })
      : input({ maxlength: String(AD_LENGTHS[name]) });
    control.value = state[name];
    control.addEventListener("input", () => { state[name] = control.value; showPreview(); });
    textInputs[name] = control;
    return field(label, control, `At most ${AD_LENGTHS[name]} characters`);
  };
  const fontSelect = select(AD_FONTS, state.font);
  fontSelect.addEventListener("change", () => { state.font = fontSelect.value; showPreview(); });
  const artSelect = select(AD_ARTS, state.art);
  artSelect.addEventListener("change", () => { state.art = artSelect.value; showPreview(); });

  const colorA = el("input", { type: "color", class: "ad-color", value: (state.colors || AD_PALETTES[0])[0] });
  const colorB = el("input", { type: "color", class: "ad-color", value: (state.colors || AD_PALETTES[0])[1] });
  const colorRow = el("div", { class: "ad-colors" }, colorA, el("span", { text: "→" }), colorB,
    qbtn("🎲 Shuffle", "c-grey", () => {
      [colorA.value, colorB.value] = randomOf(AD_PALETTES);
      state.colors = [colorA.value, colorB.value];
      showPreview();
    }));
  colorRow.hidden = state.colors === null;
  for (const picked of [colorA, colorB]) {
    picked.addEventListener("input", () => { state.colors = [colorA.value, colorB.value]; showPreview(); });
  }
  const colorMode = segmented([["random", "Random each time"], ["chosen", "Chosen"]], state.colors ? "chosen" : "random", (value) => {
    state.colors = value === "chosen" ? [colorA.value, colorB.value] : null;
    colorRow.hidden = value !== "chosen";
    showPreview();
  });

  const surprise = qbtn("🎲 Random font and drawing", "c-blue", () => {
    state.font = randomOf(AD_FONTS.slice(1))[0];
    state.art = randomOf(AD_ARTS.slice(1))[0];
    fontSelect.value = state.font;
    artSelect.value = state.art;
    showPreview();
  });

  fill(modal.body, el("div", { class: "ad-editor" },
    el("div", { class: "ad-editor-form" },
      text("product", "Product"), text("headline", "Headline"), text("body", "Text", true), text("cta", "Button"),
      el("div", { class: "ad-two" }, field("Font", fontSelect), field("Drawing, when there are no images", artSelect)),
      surprise,
      field("Banner colours", el("div", {}, colorMode, colorRow)),
      el("div", { class: "pw-field" }, el("span", { class: "pw-label" }, `Images (${AD_MAX_IMAGES} at most, 1 MiB each)`),
        images, el("span", { class: "pw-hint", text: "Several are shown in turn. With none, the app draws the chosen drawing." })),
      message),
    preview));
  showImages();
  showPreview();

  const next = el("button", { type: "button", class: "btn gold", text: replacing ? "Save" : "Store" });
  fill(modal.foot, el("button", { type: "button", class: "btn", text: "Cancel", onclick: modal.close }), next);
  next.addEventListener("click", async () => {
    next.disabled = true;
    try {
      const uploads = await Promise.all(state.uploads.map((upload) => readAsBase64(upload.file)));
      const args = {
        product: state.product, headline: state.headline, body: state.body, cta: state.cta,
        font: state.font, art: state.art, colors: state.colors, images: uploads, keep_images: state.keep,
        ...(replacing ? { id: item.id, replace: true } : {}),
      };
      modal.close();
      change("ads.add", args, {
        title: replacing ? `Save ${item.id}` : "Store a developer ad",
        describe: el("p", { class: "pw-hint", text: "Only developers' accounts see it, after their app's next refresh." }),
        after: () => open("ads"),
        back: () => adEditor({ ...item, ...state, images: state.keep, uploads: state.uploads }, replacing),
      });
    } catch (error) {
      fill(message, errorBox(error));
      next.disabled = false;
    }
  });
}

let adTab = "current";

async function adsView() {
  const subtitle = "Made-up ads developers' apps show at random moments, besides their own";
  fill(main, head("Developer ads", subtitle), skeleton());
  let items;
  let appAds;
  try {
    [items, appAds] = await Promise.all([api("/api/ads?ended=true"), api("/api/ads/app")]);
  } catch (error) {
    fill(main, head("Developer ads", subtitle), errorBox(error));
    return;
  }
  const ended = items.filter((item) => item.state === "ended");
  const current = items.filter((item) => item.state !== "ended");
  const shown = adTab === "ended" ? ended : current;
  fill(main,
    head("Developer ads", canChange("ads.add") ? subtitle : "Read-only here; store them on the server: python scripts/admin.py ads add"),
    el("div", { class: "toolbar" },
      segmented([["current", `Shown ${current.length}`], ["ended", `Ended ${ended.length}`]], adTab, (value) => { adTab = value; adsView(); }),
      canChange("ads.add") ? qbtn("New ad", "c-gold", () => adEditor()) : null),
    shown.length ? el("div", { class: "ad-list" }, shown.map(adRow))
      : el("section", { class: "card" }, emptyState(adTab === "ended" ? "No ad has ended yet" : "No developer ads: the apps show only their own", "ads")),
    appAdsCard(appAds));
}

// --- Audit -----------------------------------------------------------------------------------------

async function auditView() {
  const subtitle = "Every admin action, newest first; the billing backups include it";
  fill(main, head("Audit log", subtitle), skeleton());
  let rows;
  try {
    rows = await api("/api/audit?limit=200");
  } catch (error) {
    fill(main, head("Audit log", subtitle), errorBox(error));
    return;
  }
  const filters = { kind: "", text: "" };
  const kinds = {
    changes: (row) => !row.action.startsWith("web."),
    views: (row) => row.action === "web.user_view" || row.action === "web.user_search",
    access: (row) => row.action === "web.lower" || row.action === "web.restore",
  };
  const text = searchBox({ placeholder: "filter by action or who" });
  const results = el("div");
  const show = () => {
    const needle = filters.text.toLowerCase();
    const shown = rows.filter((row) => (!filters.kind || kinds[filters.kind](row)) && (!needle || `${row.action} ${row.actor}`.toLowerCase().includes(needle)));
    fill(results, el("section", { class: "card" }, table([
      { label: "When", render: (row) => when(row.at) },
      { label: "Who", render: (row) => el("span", { class: "mono", text: row.actor }) },
      { label: "Action", render: (row) => badge(row.action, kinds.access(row) ? "bad" : kinds.views(row) ? "info" : "busy") },
      { label: "Target", render: (row) => (row.target ? el("span", { class: "mono", text: shortId(row.target) }) : "–") },
      { label: "Detail", render: (row) => row.detail || "–" },
      { label: "Reason", render: (row) => row.reason || "–" },
    ], shown, { empty: "No admin actions match", emptyIcon: "audit" })));
  };
  text.box.addEventListener("input", () => { filters.text = text.box.value.trim(); show(); });
  fill(main, head("Audit log", subtitle, refreshButton(() => auditView())),
    el("div", { class: "toolbar" },
      chips([["", "All", "c-grey"], ["changes", "Changes", "c-gold"], ["views", "Account views", "c-blue"], ["access", "Access", "c-red"]],
        "", (value) => { filters.kind = value; show(); }),
      el("div", {}, text.node)),
    results);
  show();
}

// --- Access ---------------------------------------------------------------------------------------
// It can only go down, applies to every administrator, and only the server's
// command line raises it again. So it takes two steps, nothing is
// preselected, and the new access name must be typed exactly.

const MODE_TEXT = {
  "read-only": "The page shows everything but changes nothing.",
  disabled: "The page shows nothing but how to restore it.",
};

function accessView() {
  const now = el("div", { class: "stats" }, stat("Access now", me.effective, null, "lit"), stat("ADMIN_WEB_MODE", me.configured),
    stat("Changes allowed", me.actions.length ? String(me.actions.length) : "none"));
  if (!me.lower_to.length) {
    fill(main, head("Access", "Lower this page's access"), now, alertBox("info", "It cannot be lowered further."));
    return;
  }
  const reason = input({ maxlength: "300", placeholder: "Required; no email addresses" });
  const choices = me.lower_to.map((mode) => el("label", {}, el("input", { type: "radio", name: "mode", value: mode }),
    el("span", {}, el("strong", { text: mode }), el("small", { text: MODE_TEXT[mode] }))));
  const message = el("div");
  const next = el("button", { type: "button", class: "btn danger", text: "Continue" });
  next.addEventListener("click", async () => {
    const chosen = choices.map((label) => label.querySelector("input")).find((radio) => radio.checked);
    if (!chosen) { fill(message, errorBox(new Error("Choose the new access"))); return; }
    try {
      const planned = await post("/api/access/plan", { mode: chosen.value, reason: reason.value });
      lowerConfirm(planned, reason.value);
    } catch (error) {
      fill(message, errorBox(error));
    }
  });
  fill(main,
    head("Access", "Lower this page's access, for example when a signed-in device is lost"),
    now,
    alertBox("warn", "Lowering applies at once to every administrator. Nothing on this page raises it again: only the server's command line does (python scripts/admin.py web restore)."),
    el("section", { class: "card lit-card" }, cardHead("access", "red", "Lower to", "Choose the new access; you will type its name to confirm"),
      el("div", { class: "choice" }, choices), field("Reason", reason), message, el("div", { class: "btn-row" }, next)));
}

function lowerConfirm(planned, reason) {
  const modal = openModal({ title: `Lower access to ${planned.mode}` });
  const typed = input({ "aria-label": `Type ${planned.type_to_confirm}` });
  const apply = el("button", { type: "button", class: "btn danger solid", text: `Lower to ${planned.mode}`, disabled: true });
  const message = el("div");
  typed.addEventListener("input", () => { apply.disabled = typed.value.trim() !== planned.type_to_confirm; });
  // Enter never applies it; only the button does.
  typed.addEventListener("keydown", (event) => { if (event.key === "Enter") event.preventDefault(); });
  apply.addEventListener("click", async () => {
    apply.disabled = true;
    try {
      me = await post("/api/access/lower", { mode: planned.mode, reason, token: planned.token, expires: planned.expires, confirm: typed.value });
      modal.close();
      toast(`Access lowered to ${planned.mode}`);
      start();
    } catch (error) {
      fill(message, errorBox(error));
    }
  });
  modal.body.append(
    el("div", { class: "change-summary" },
      el("div", { class: "delta" }, planned.current, el("span", { class: "arrow", text: "→" }), planned.mode),
      facts([["Applies to", planned.applies_to], ["Undo", planned.undo]])),
    field(el("span", {}, "Type ", el("strong", { class: "mono", text: planned.type_to_confirm }), " to confirm, within two minutes"), typed),
    message);
  modal.foot.append(el("button", { type: "button", class: "btn", text: "Back out", onclick: modal.close }), apply);
}

// --- Start -------------------------------------------------------------------------------------------

const VIEWS = { overview, jobs, users, billing, limits: limitsView, nodes: nodesView, announcements: announcementsView, ads: adsView, audit: auditView, access: accessView };

// On phones the sections fold into a menu under the header.
function showMenu(on) {
  document.querySelector(".adm-side").classList.toggle("menu-open", on);
  document.getElementById("menu").setAttribute("aria-expanded", String(on));
}

function setCurrent(view) {
  for (const button of document.querySelectorAll(".adm-nav button")) {
    if (button.dataset.view === view) {
      button.setAttribute("aria-current", "page");
      // On phones the menu button names the section shown.
      document.getElementById("menu-label").textContent = button.textContent.replace(/\d+/g, "").trim();
    } else {
      button.removeAttribute("aria-current");
    }
  }
}

function open(view) {
  showMenu(false);
  currentView = view;
  setCurrent(view);
  // Only the section's name: never an account or a job, which stay out of the history.
  history.replaceState(null, "", `#${view}`);
  clearInterval(refreshTimer);
  // Only reads what is live now; nothing is kept between refreshes.
  refreshTimer = setInterval(() => {
    if (document.visibilityState !== "visible" || modalRoot.firstChild) return;
    if (currentView === "overview") overview();
    else loadStatus().catch(() => {});
  }, REFRESH_SECONDS * 1000);
  window.scrollTo(0, 0);
  VIEWS[view]();
}

function rerender() {
  if (currentView) VIEWS[currentView]();
}

async function start() {
  try {
    me = await api("/api/me");
  } catch (error) {
    document.getElementById("who").textContent = "Not signed in";
    fill(main, head("Server Panel", null), errorBox(error));
    return;
  }
  document.getElementById("who").textContent = me.email;
  const mode = document.getElementById("mode");
  mode.textContent = me.effective;
  mode.className = `tag ${me.effective}`;
  const nav = document.getElementById("nav");
  if (me.effective === "disabled") {
    nav.hidden = true;
    document.getElementById("menu").hidden = true;
    clearInterval(refreshTimer);
    fill(main, head("Disabled", "This page's access was lowered"),
      (me.lowerings || []).map((row) => alertBox("error", `Lowered to ${row.mode} by ${row.actor} at ${when(row.at)}: ${row.reason || "no reason"}`)),
      el("section", { class: "card lit-card" }, cardHead("access", "gold", "Restore it on the server", "Only the command line raises it again"),
        el("pre", { class: "code", text: "python scripts/admin.py web restore --reason \"…\"" })));
    return;
  }
  nav.hidden = false;
  document.getElementById("menu").hidden = false;
  try {
    await loadStatus();
  } catch {
    // Each view reports its own errors.
  }
  const asked = location.hash.slice(1);
  open(currentView && VIEWS[currentView] ? currentView : Object.hasOwn(VIEWS, asked) ? asked : "overview");
}

document.getElementById("menu").addEventListener("click", () =>
  showMenu(!document.querySelector(".adm-side").classList.contains("menu-open")));
document.addEventListener("keydown", (event) => { if (event.key === "Escape") showMenu(false); });
document.getElementById("nav").addEventListener("click", (event) => {
  const view = event.target.closest("button")?.dataset.view;
  if (view) open(view);
});
start();

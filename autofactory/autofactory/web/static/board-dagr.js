// Dagr-backed renderer for the source -> work -> Shipped work graph. graph.js
// stays the frozen fallback and the ?graph=classic renderer; the helpers below
// mirror its validation, sizing, card text and SVG contract.
import { Graph } from "./vendor/dagr/dagr-graph/dist/index.js";
import { layout } from "./vendor/dagr/dagr-layout/dist/index.js";
import { renderWorkGraph } from "./graph.js";

const SVG_NS = "http://www.w3.org/2000/svg";
const CARD_WIDTH = 280;
const SOURCE_WIDTH = 160;
const SOURCE_HEIGHT = 54;
const DRAIN_WIDTH = 160;
const DRAIN_HEIGHT = 64;
const COLUMN_GAP = 100;
const ROW_GAP = 22;
const PADDING = 36;
const CHARS_PER_LINE = 36;
const BUTTON_HEIGHT = 20;
const BUTTON_GAP = 6;
const BUTTON_PAD = 12;
const BUTTON_CHAR_WIDTH = 6;
const ZOOM_MIN = 0.5;
const ZOOM_MAX = 2.5;
const ZOOM_STEP = 1.1;
const BUTTON_LABELS = {
  inspect: "Inspect",
  promote: "Promote",
  advance: "Advance",
  retry: "Retry",
  park: "Park",
  cancel: "Cancel",
  stop: "Stop",
};
let renderSequence = 0;

function itemId(item) {
  return item && item.id != null ? String(item.id) : "";
}

function stableCompare(a, b) {
  const left = String(a);
  const right = String(b);
  return left < right ? -1 : left > right ? 1 : 0;
}

function wrapText(value, maxChars = CHARS_PER_LINE) {
  const words = String(value ?? "").split(/\s+/).filter(Boolean);
  if (!words.length) return [""];
  const lines = [];
  let line = "";
  for (const original of words) {
    let word = original;
    while (word.length > maxChars) {
      if (line) {
        lines.push(line);
        line = "";
      }
      lines.push(word.slice(0, maxChars));
      word = word.slice(maxChars);
    }
    if (!line) line = word;
    else if (`${line} ${word}`.length <= maxChars) line += ` ${word}`;
    else {
      lines.push(line);
      line = word;
    }
  }
  if (line) lines.push(line);
  return lines;
}

function nodeKind(node) {
  if (node.kind === "source" || node.kind === "drain") return node.kind;
  const id = itemId(node);
  if (id.startsWith("source:")) return "source";
  if (id === "drain:shipped") return "drain";
  return "item";
}

function isTerminal(node) {
  return node.stage === "done" || node.stage === "retired";
}

function actionsFor(node) {
  if (isTerminal(node)) return ["inspect"];
  if (node.status === "troubleshooting") return ["inspect", "stop"];
  if (node.track === "production") {
    return node.stage === "discovery" ? ["inspect", "promote"] : ["inspect", "retry", "park", "cancel"];
  }
  return ["inspect", "advance", "retry", "park", "cancel"];
}

function cardContent(node, actions) {
  const title = wrapText(node.title || node.id, 34);
  const stateLine = node.readiness
    ? `readiness: ${node.readiness} · ${node.stage} · ${node.status}`
    : `state: ${node.stage} · ${node.status}`;
  const state = wrapText(stateLine, CHARS_PER_LINE);
  const details = [
    ...wrapText(`origin: ${node.track} · ${node.target_lane || "no lane"} · tier ${node.priority_tier ?? "—"}`, CHARS_PER_LINE),
  ];
  const critical = node.critical_path || {};
  const criticalIds = Array.isArray(critical.ids) ? critical.ids : [];
  if (node.status === "troubleshooting") {
    details.push(
      ...wrapText(
        `troubleshooting: attempt ${node.troubleshooting_attempts || 1}/3 · ${node.last_error_sig || "no signature"}`,
        CHARS_PER_LINE
      )
    );
  }
  if (criticalIds.length) {
    details.push(...wrapText(`critical: ${criticalIds.join(" → ")} (${critical.hours ?? 0}h)`, CHARS_PER_LINE));
  } else {
    const drain = node.drain || {};
    details.push(
      ...wrapText(`critical: clear · ${drain.remaining_states ?? 0} states to ${drain.stage || "done"}`, CHARS_PER_LINE)
    );
  }
  details.push(
    ...wrapText(
      `Weight: ${node.weight ?? "—"} · Requested: ${node.node_cost ?? "—"} ${Number(node.node_cost) === 1 ? "node" : "nodes"}`,
      CHARS_PER_LINE
    )
  );

  const holders = [];
  if (node.active_lease) {
    const lease = node.active_lease;
    const hosts = Array.isArray(lease.node_ids) ? lease.node_ids.join(", ") : "unknown nodes";
    holders.push(...wrapText(`Active lease · ${lease.holder || "unknown holder"} · ${hosts}`, CHARS_PER_LINE));
  }
  const gates = Array.isArray(node.pending_gates) ? node.pending_gates : [];
  if (gates.length) {
    holders.push(
      ...wrapText(`Pending gate${gates.length === 1 ? "" : "s"}: ${gates.map((gate) => gate.gate_type).join(", ")}`, CHARS_PER_LINE)
    );
  }

  const buttonRow = actions.length ? 8 + BUTTON_HEIGHT : 0;
  const height = Math.max(
    104,
    23 + title.length * 17 + 2 + (state.length + details.length + holders.length) * 15 + buttonRow + 8
  );
  return { title, state, details, holders, height };
}

export function measureCard(node) {
  const kind = nodeKind(node);
  if (kind === "source") return { width: SOURCE_WIDTH, height: SOURCE_HEIGHT };
  if (kind === "drain") return { width: DRAIN_WIDTH, height: DRAIN_HEIGHT };
  return { width: CARD_WIDTH, height: cardContent(node, actionsFor(node)).height };
}

function edgeKey(blockerId, blockedId) {
  return `${blockerId}\u0000${blockedId}`;
}

export function buildDagrGraph(graphData) {
  const issues = [];
  const nodes = new Map();
  let invalidNodes = 0;
  for (const raw of Array.isArray(graphData?.nodes) ? graphData.nodes : []) {
    const id = itemId(raw);
    if (!id || nodes.has(id)) {
      invalidNodes += 1;
      continue;
    }
    nodes.set(id, { ...raw, id, kind: nodeKind(raw) });
  }
  if (invalidNodes) issues.push(`Ignored ${invalidNodes} node record${invalidNodes === 1 ? "" : "s"} with missing or duplicate IDs.`);

  const edges = [];
  const edgeKeys = new Set();
  let invalidEdges = 0;
  for (const raw of Array.isArray(graphData?.edges) ? graphData.edges : []) {
    const blockerId = String(raw?.blocker_id ?? "");
    const blockedId = String(raw?.blocked_id ?? "");
    if (!nodes.has(blockerId) || !nodes.has(blockedId)) {
      invalidEdges += 1;
      continue;
    }
    const key = edgeKey(blockerId, blockedId);
    if (edgeKeys.has(key)) continue;
    edgeKeys.add(key);
    let kind = raw?.kind;
    if (kind !== "flow" && kind !== "blocker") {
      kind = nodes.get(blockerId).kind === "source" || nodes.get(blockedId).kind === "drain" ? "flow" : "blocker";
    }
    edges.push({ blocker_id: blockerId, blocked_id: blockedId, kind });
  }
  if (invalidEdges) issues.push(`Ignored ${invalidEdges} dependency edge${invalidEdges === 1 ? "" : "s"} with a missing endpoint.`);
  edges.sort((a, b) => stableCompare(a.blocker_id, b.blocker_id) || stableCompare(a.blocked_id, b.blocked_id));

  // Dagr ranks top-to-bottom, so every node is measured in the page's
  // left-to-right orientation and handed over transposed.
  const graph = new Graph();
  for (const node of nodes.values()) {
    const size = measureCard(node);
    graph.addNode({ id: node.id, attrs: { size: { width: size.height, height: size.width } } });
  }
  for (const edge of edges) {
    graph.addEdge({ id: edgeKey(edge.blocker_id, edge.blocked_id), source: edge.blocker_id, target: edge.blocked_id });
  }
  return { graph, nodes, edges, issues };
}

export function layoutDagrBoard(graphData) {
  const { graph, nodes, edges, issues } = buildDagrGraph(graphData);
  if (!nodes.size) return { nodes, positions: new Map(), edges: [], issues, width: 0, height: 0 };

  const result = layout({
    graph,
    config: { nodeSize: (node) => node.attrs.size, nodeSep: ROW_GAP, rankSep: COLUMN_GAP },
  });
  const { bounds } = result;
  const positions = new Map();
  for (const [id, point] of result.nodes) {
    // Dagr reports node centres; the page's positions are top-left corners.
    positions.set(id, {
      x: point.y - bounds.y + PADDING - point.height / 2,
      y: point.x - bounds.x + PADDING - point.width / 2,
      width: point.height,
      height: point.width,
      kind: nodes.get(id).kind,
    });
  }
  const routedEdges = [];
  for (const edge of edges) {
    const routed = result.edges.get(edgeKey(edge.blocker_id, edge.blocked_id));
    if (!routed) continue;
    routedEdges.push({
      ...edge,
      points: routed.points.map((point) => ({ x: point.y - bounds.y + PADDING, y: point.x - bounds.x + PADDING })),
    });
  }
  return {
    nodes,
    positions,
    edges: routedEdges,
    issues,
    width: bounds.height + PADDING * 2,
    height: bounds.width + PADDING * 2,
  };
}

function svgElement(name, attrs = {}) {
  const element = document.createElementNS(SVG_NS, name);
  for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, String(value));
  return element;
}

function arrowDefs(svg) {
  const id = `dagr-graph-arrow-${++renderSequence}`;
  const defs = svgElement("defs");
  const marker = svgElement("marker", {
    id,
    markerWidth: 9,
    markerHeight: 8,
    refX: 8,
    refY: 4,
    orient: "auto",
    markerUnits: "strokeWidth",
  });
  marker.appendChild(svgElement("path", { d: "M 0 0 L 9 4 L 0 8 z", class: "graph-arrowhead" }));
  defs.appendChild(marker);
  svg.appendChild(defs);
  return id;
}

function appendCard(svg, node, position, options = {}) {
  const actions = actionsFor(node);
  const content = cardContent(node, actions);
  const id = itemId(node);
  const gates = Array.isArray(node.pending_gates) ? node.pending_gates : [];
  const group = svgElement("g", {
    class: "graph-node",
    role: "button",
    tabindex: "0",
    "data-item-id": id,
    "aria-label": `${node.title || id}. ${node.readiness ? `${node.readiness}, ` : ""}${node.track} track, ${node.stage}, ${node.status}. Weight ${node.weight ?? "unknown"}. Requested ${node.node_cost ?? "unknown"} nodes.`,
  });
  if (node.readiness) group.setAttribute("data-work-state", node.readiness);
  group.style.cursor = "pointer";
  const select = () => options.onSelectItem && options.onSelectItem(id);
  group.addEventListener("click", select);
  group.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      select();
    }
  });
  group.appendChild(
    svgElement("rect", {
      x: position.x,
      y: position.y,
      width: position.width,
      height: position.height,
      rx: 8,
      class: `graph-node-card${gates.length ? " has-gate" : node.active_lease ? " has-lease" : ""}`,
    })
  );
  if (node.readiness) {
    group.appendChild(
      svgElement("rect", {
        x: position.x + 1,
        y: position.y + 6,
        width: 4,
        height: Math.max(0, position.height - 12),
        rx: 2,
        class: "graph-state-bar",
      })
    );
  }

  let lineY = position.y + 23;
  for (const line of content.title) {
    const text = svgElement("text", { x: position.x + 12, y: lineY, class: "graph-node-title" });
    text.textContent = line;
    group.appendChild(text);
    lineY += 17;
  }
  lineY += 2;
  for (const line of content.state) {
    const text = svgElement("text", { x: position.x + 12, y: lineY, class: "graph-node-state" });
    text.textContent = line;
    group.appendChild(text);
    lineY += 15;
  }
  for (const line of content.details) {
    const text = svgElement("text", { x: position.x + 12, y: lineY, class: "graph-node-meta" });
    text.textContent = line;
    group.appendChild(text);
    lineY += 15;
  }
  for (const line of content.holders) {
    const text = svgElement("text", { x: position.x + 12, y: lineY, class: "graph-node-holder" });
    text.textContent = line;
    group.appendChild(text);
    lineY += 15;
  }

  let buttonX = position.x + 12;
  for (const action of actions) {
    const label = BUTTON_LABELS[action] || action;
    const buttonWidth = Math.max(30, label.length * BUTTON_CHAR_WIDTH + BUTTON_PAD);
    const button = svgElement("g", {
      class: "graph-action",
      role: "button",
      tabindex: "0",
      "data-action": action,
      "data-item-id": id,
      "aria-label": `${label} ${node.title || id}`,
    });
    button.appendChild(
      svgElement("rect", {
        x: buttonX,
        y: lineY + 8,
        width: buttonWidth,
        height: BUTTON_HEIGHT,
        rx: 4,
        class: "graph-action-bg",
      })
    );
    const text = svgElement("text", {
      x: buttonX + buttonWidth / 2,
      y: lineY + 8 + 14,
      "text-anchor": "middle",
      class: "graph-action-text",
    });
    text.textContent = label;
    button.appendChild(text);
    const fire = (event) => {
      event.preventDefault?.();
      event.stopPropagation?.();
      if (options.onAction) options.onAction(id, action);
    };
    button.addEventListener("click", fire);
    button.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") fire(event);
    });
    group.appendChild(button);
    buttonX += buttonWidth + BUTTON_GAP;
  }

  svg.appendChild(group);
  return group;
}

function appendSource(svg, node, position) {
  const group = svgElement("g", { class: "graph-node-source", "data-node-id": node.id });
  group.appendChild(
    svgElement("rect", {
      x: position.x,
      y: position.y,
      width: position.width,
      height: position.height,
      rx: 8,
      class: "graph-node-card",
    })
  );
  const title = svgElement("text", { x: position.x + 12, y: position.y + 24, class: "graph-node-title" });
  title.textContent = `${node.label || node.id} · ${node.count ?? 0}`;
  group.appendChild(title);
  const meta = svgElement("text", { x: position.x + 12, y: position.y + 42, class: "graph-node-meta" });
  meta.textContent = "source";
  group.appendChild(meta);
  svg.appendChild(group);
}

function appendDrain(svg, node, position) {
  const group = svgElement("g", { class: "graph-node-drain", "data-node-id": node.id });
  group.appendChild(
    svgElement("rect", {
      x: position.x,
      y: position.y,
      width: position.width,
      height: position.height,
      rx: 8,
      class: "graph-node-card",
    })
  );
  const title = svgElement("text", {
    x: position.x + position.width / 2,
    y: position.y + position.height / 2 + 5,
    "text-anchor": "middle",
    class: "graph-node-title",
  });
  title.textContent = node.label || "Shipped";
  group.appendChild(title);
  svg.appendChild(group);
}

function clampBoardZoom(value) {
  return Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, value));
}

function readBoardZoom(container) {
  const raw = Number(container.dataset && container.dataset.zoom);
  return Number.isFinite(raw) && raw > 0 ? clampBoardZoom(raw) : 1;
}

function applyBoardZoom(container, svg, board, value) {
  const zoom = clampBoardZoom(value);
  svg.setAttribute("width", board.width * zoom);
  svg.setAttribute("height", board.height * zoom);
  if (container.dataset) container.dataset.zoom = String(zoom);
  // FakeElement harnesses have no DOMStringMap; give them a plain object to persist into.
  else container.dataset = { zoom: String(zoom) };
  return zoom;
}

export function renderDagrBoard(container, graphData, options = {}) {
  if (options.classic) {
    renderWorkGraph(container, graphData, options);
    return;
  }
  const onSelectItem = typeof options.onSelectItem === "function" ? options.onSelectItem : () => {};
  const onAction = typeof options.onAction === "function" ? options.onAction : () => {};

  let board;
  try {
    board = layoutDagrBoard(graphData);
  } catch (error) {
    console.warn("Dagr layout failed; falling back to the classic work graph.", error);
    renderWorkGraph(container, graphData, options);
    return;
  }
  if (![...board.positions.values()].some((position) => position.kind === "item")) {
    renderWorkGraph(container, graphData, options);
    return;
  }

  const scrollLeft = container.scrollLeft;
  const scrollTop = container.scrollTop;
  const focusedId = document.activeElement?.getAttribute?.("data-item-id") || "";
  container.innerHTML = "";

  if (board.issues.length) {
    const notice = document.createElement("p");
    notice.className = "graph-warning";
    notice.setAttribute("role", "status");
    notice.textContent = board.issues.join(" ");
    container.appendChild(notice);
  }

  const svg = svgElement("svg", {
    width: board.width,
    height: board.height,
    viewBox: `0 0 ${board.width} ${board.height}`,
    role: "group",
    "aria-label": "Source to Shipped work graph",
  });
  container.appendChild(svg);
  const markerId = arrowDefs(svg);

  let zoom = applyBoardZoom(container, svg, board, readBoardZoom(container));
  svg.addEventListener("wheel", (event) => {
    if (!event.deltaY) return;
    event.preventDefault?.();
    const next = clampBoardZoom(zoom * (event.deltaY < 0 ? ZOOM_STEP : 1 / ZOOM_STEP));
    if (next === zoom) return;
    const rect = typeof svg.getBoundingClientRect === "function" ? svg.getBoundingClientRect() : null;
    const anchorX = rect && Number.isFinite(event.clientX) ? event.clientX - rect.left : null;
    const anchorY = rect && Number.isFinite(event.clientY) ? event.clientY - rect.top : null;
    const previous = zoom;
    zoom = applyBoardZoom(container, svg, board, next);
    if (anchorX !== null && anchorY !== null) {
      const ratio = next / previous;
      container.scrollLeft = (container.scrollLeft + anchorX) * ratio - anchorX;
      container.scrollTop = (container.scrollTop + anchorY) * ratio - anchorY;
    }
  });

  let drag = null;
  svg.addEventListener("pointerdown", (event) => {
    if (typeof event.button === "number" && event.button !== 0) return;
    const target = event.target;
    if (target && typeof target.closest === "function" && target.closest('[role="button"]')) return;
    drag = {
      x: Number(event.clientX) || 0,
      y: Number(event.clientY) || 0,
      left: container.scrollLeft,
      top: container.scrollTop,
    };
    event.preventDefault?.();
    if (typeof svg.setPointerCapture === "function" && event.pointerId !== undefined) {
      svg.setPointerCapture(event.pointerId);
    }
  });
  svg.addEventListener("pointermove", (event) => {
    if (!drag) return;
    event.preventDefault?.();
    container.scrollLeft = drag.left - ((Number(event.clientX) || 0) - drag.x);
    container.scrollTop = drag.top - ((Number(event.clientY) || 0) - drag.y);
  });
  const endDrag = () => {
    drag = null;
  };
  svg.addEventListener("pointerup", endDrag);
  svg.addEventListener("pointercancel", endDrag);

  const edgeElements = [];
  for (const edge of board.edges) {
    const classes = ["graph-edge"];
    if (edge.kind === "flow") classes.push("graph-edge-flow");
    const baseClass = classes.join(" ");
    const polyline = svgElement("polyline", {
      points: edge.points.map((point) => `${point.x},${point.y}`).join(" "),
      class: baseClass,
      "data-blocker-id": edge.blocker_id,
      "data-blocked-id": edge.blocked_id,
      "marker-end": `url(#${markerId})`,
    });
    svg.appendChild(polyline);
    edgeElements.push({ element: polyline, baseClass, from: edge.blocker_id, to: edge.blocked_id });
  }

  const nodeElements = [];
  for (const [id, position] of board.positions) {
    const node = board.nodes.get(id);
    if (!node) continue;
    if (position.kind === "source") {
      appendSource(svg, node, position);
    } else if (position.kind === "drain") {
      appendDrain(svg, node, position);
    } else {
      const element = appendCard(svg, node, position, { onSelectItem, onAction });
      nodeElements.push({ element, id, baseClass: "graph-node" });
    }
  }

  const highlight = (selectedId) => {
    for (const edge of edgeElements) {
      const incident = edge.from === selectedId || edge.to === selectedId;
      edge.element.setAttribute("class", `${edge.baseClass}${incident ? " is-active" : " is-muted"}`);
    }
    for (const node of nodeElements) {
      node.element.setAttribute("class", `${node.baseClass}${node.id === selectedId ? " is-active" : " is-muted"}`);
    }
  };
  const clearHighlight = () => {
    for (const edge of edgeElements) edge.element.setAttribute("class", edge.baseClass);
    for (const node of nodeElements) node.element.setAttribute("class", node.baseClass);
  };
  for (const node of nodeElements) {
    node.element.addEventListener("mouseenter", () => highlight(node.id));
    node.element.addEventListener("mouseleave", clearHighlight);
    node.element.addEventListener("focus", () => highlight(node.id));
    node.element.addEventListener("blur", clearHighlight);
  }

  if (focusedId) {
    const target = [...container.querySelectorAll("[data-item-id]")].find(
      (element) =>
        element.getAttribute("data-item-id") === focusedId &&
        String(element.getAttribute("class") || "")
          .split(" ")
          .includes("graph-node")
    );
    target?.focus({ preventScroll: true });
  }
  container.scrollLeft = scrollLeft;
  container.scrollTop = scrollTop;
}

// Dagr-backed renderer for the source -> work -> Shipped work graph. graph.js
// stays the frozen fallback and the ?graph=classic renderer; the helpers below
// mirror its validation, sizing, card text and SVG contract.
import { Graph } from "./vendor/dagr/dagr-graph/dist/index.js";
import { layout } from "./vendor/dagr/dagr-layout/dist/index.js";
import { renderWorkGraph } from "./graph.js";

const SVG_NS = "http://www.w3.org/2000/svg";
const CARD_WIDTH = 280;
const SOURCE_WIDTH = 220;
const SOURCE_HEIGHT = 96;
const DRAIN_WIDTH = 220;
const DRAIN_HEIGHT = 96;
const COLUMN_GAP = 100;
const ROW_GAP = 22;
const PADDING = 36;
// A flat rank (many items fed only by sources) otherwise stacks into one
// five-thousand-pixel column; wrap it into bands this many rows tall.
const MAX_ROWS_PER_COLUMN = 5;
const EDGE_LANE = 40;
const CHARS_PER_LINE = 36;
const BUTTON_HEIGHT = 20;
const BUTTON_GAP = 6;
const BUTTON_PAD = 12;
const BUTTON_CHAR_WIDTH = 6;
const ZOOM_MIN = 0.35;
const ZOOM_MAX = 2.5;
const ZOOM_STEP = 1.1;
const BUTTON_LABELS = {
  inspect: "Inspect",
  promote: "Promote",
  advance: "Advance",
  retry: "Retry",
  park: "Park",
  cancel: "Cancel",
  kill: "Axe",
  stop: "Stop",
  gate: "Open gate",
  budget: "Set budget",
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
  const gate = node && node.waiting_gate && node.waiting_gate.href ? ["gate"] : [];
  const budget = node && node.card && node.card.budget_editor ? ["budget"] : [];
  if (isTerminal(node)) return ["inspect"];
  if (node.status === "troubleshooting") return ["inspect", "stop", "kill", ...budget, ...gate];
  if (node.track === "discovery") {
    return ["inspect", "promote", "kill", ...budget, ...gate];
  }
  if (node.track === "production") {
    return node.stage === "discovery"
      ? ["inspect", "promote", "kill", ...budget, ...gate]
      : ["inspect", "retry", "park", "cancel", "kill", ...budget, ...gate];
  }
  return ["inspect", "advance", "retry", "park", "cancel", "kill", ...budget, ...gate];
}

// The API's placement report: a task it could not route or that has no next
// action. The board shows this as a system error, never as a neutral list.
export function placementErrors(graphData) {
  const data = graphData && typeof graphData === "object" ? graphData : {};
  const raw = Array.isArray(data.unreachable)
    ? data.unreachable
    : Array.isArray(data.placement_errors)
      ? data.placement_errors
      : [];
  const rows = [];
  const seen = new Set();
  for (const entry of raw) {
    const card = entry && typeof entry === "object" ? entry : { item_id: String(entry || "") };
    const id = String(card.item_id || card.id || "");
    if (!id || seen.has(id)) continue;
    seen.add(id);
    rows.push({
      id,
      title: String(card.title || id),
      kind: String(card.kind || "no_path"),
      reason: String(card.reason || "the graph could not place it"),
      action: String(card.action || ""),
    });
  }
  return rows;
}

// One prominent error banner naming the unplaced task ids and the repair action.
export function renderPlacementWarning(banner, errors) {
  if (!banner) return;
  banner.innerHTML = "";
  if (!Array.isArray(errors) || errors.length === 0) {
    banner.hidden = true;
    return;
  }
  banner.hidden = false;
  const heading = document.createElement("strong");
  heading.textContent = `The board failed to place ${errors.length} task(s): `;
  banner.appendChild(heading);
  const detail = document.createElement("span");
  detail.textContent = errors
    .map(
      (row) =>
        `${row.id}${row.title && row.title !== row.id ? ` (${row.title})` : ""} — ${row.reason}`
    )
    .join("; ");
  banner.appendChild(detail);
  const repair = document.createElement("p");
  repair.setAttribute("class", "meta");
  const actions = [...new Set(errors.map((row) => row.action).filter(Boolean))];
  repair.textContent = actions.length
    ? `Repair: ${actions.join("; ")}.`
    : "Repair: give each task a source→Shipped path and a legal next action before reloading; report it as a factory bug if the graph builder keeps dropping it.";
  banner.appendChild(repair);
}

// The page's tokens are internal; the fallback card says them in plain words.
function humanToken(value) {
  const words = {
    pre_production: "pre-production",
    fit_assessment: "fit check",
    performance_assessment: "performance test",
    inclusion_assessment: "inclusion review",
    asset_acquisition: "asset acquisition",
    awaiting_approval: "waiting for approval",
    troubleshooting: "troubleshooting",
    support: "technical support",
  };
  const text = String(value ?? "");
  return words[text] || text.replaceAll("_", " ");
}

function fallbackCard(node) {
  const critical = node.critical_path || {};
  const criticalIds = Array.isArray(critical.ids) ? critical.ids : [];
  const drain = node.drain || {};
  const fields = [
    { label: "Origin", value: `${humanToken(node.track)} · ${node.target_lane || "no lane"} · tier ${node.priority_tier ?? "—"}` },
    {
      label: "Critical",
      value: criticalIds.length
        ? `${criticalIds.join(" → ")} (${critical.hours ?? 0}h)`
        : `clear · ${drain.remaining_states ?? 0} states to ${drain.stage || "done"}`,
    },
    {
      label: "Weight",
      value: `${node.weight ?? "—"} · requested: ${node.node_cost ?? "—"} ${Number(node.node_cost) === 1 ? "node" : "nodes"}`,
    },
  ];
  const notes = [];
  if (node.wait_reason) notes.push(String(node.wait_reason));
  if (node.status === "troubleshooting") {
    notes.push(`Troubleshooting: attempt ${node.troubleshooting_attempts || 1}/3 · ${node.last_error_sig || "no signature"}`);
  }
  if (node.active_lease) {
    const hosts = Array.isArray(node.active_lease.node_ids) ? node.active_lease.node_ids.join(", ") : "unknown nodes";
    notes.push(`Active lease · ${node.active_lease.holder || "unknown holder"} · ${hosts}`);
  }
  const gates = Array.isArray(node.pending_gates) ? node.pending_gates : [];
  if (gates.length) {
    notes.push(
      `Pending gate${gates.length === 1 ? "" : "s"}: ${gates.map((gate) => humanToken(gate.gate_type)).join(", ")}`
    );
  }
  return {
    title: node.title || node.id,
    status_indicator: node.readiness
      ? `readiness: ${humanToken(node.readiness)} · ${humanToken(node.stage)} · ${humanToken(node.status)}`
      : `state: ${humanToken(node.stage)} · ${humanToken(node.status)}`,
    fields,
    notes,
    estimates: null,
  };
}

function nodeCard(node) {
  if (node && node.card && typeof node.card === "object") return node.card;
  return fallbackCard(node);
}

function estimateText(card) {
  const estimates = card.estimates && typeof card.estimates === "object" ? card.estimates : {};
  const parts = [estimates.time, estimates.cost].filter(
    (value) => value && !String(value).startsWith("No ")
  );
  return parts.join(" · ");
}

function cardContent(node, actions) {
  const card = nodeCard(node);
  const title = wrapText(card.title || node.title || node.id, 34);
  const state = wrapText(card.status_indicator || `state: ${node.stage} · ${node.status}`, 26);
  const details = [];
  for (const row of Array.isArray(card.fields) ? card.fields : []) {
    if (!row || typeof row !== "object") continue;
    details.push(...wrapText(`${row.label}: ${row.value}`, CHARS_PER_LINE));
  }
  const estimate = estimateText(card);
  if (estimate) details.push(...wrapText(`Estimate: ${estimate}`, CHARS_PER_LINE));
  const budgetLine =
    card.budget_editor && typeof card.budget_editor === "object" ? card.budget_editor.label : "";
  if (budgetLine) details.push(...wrapText(String(budgetLine), CHARS_PER_LINE));
  const holders = [];
  for (const note of Array.isArray(card.notes) ? card.notes : []) {
    holders.push(...wrapText(String(note), CHARS_PER_LINE));
  }
  const progress =
    card.progress && typeof card.progress === "object" ? card.progress : null;
  const progressHeight = progress ? 30 : 0;

  const buttonRow = actions.length ? 8 + BUTTON_HEIGHT : 0;
  const height = Math.max(
    104,
    23 + title.length * 18 + 2 + (state.length + details.length + holders.length) * 16 + progressHeight + buttonRow + 8
  );
  return { title, state, details, holders, progress, height };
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

// Dagr stacks a whole rank in one column; wrap it into top-aligned bands laid
// out left-to-right so a wide rank fills the canvas instead of stretching it.
function packRankColumns(positions) {
  const byRank = new Map();
  for (const [id, position] of positions) {
    const rank = Math.round(position.x);
    if (!byRank.has(rank)) byRank.set(rank, []);
    byRank.get(rank).push([id, position]);
  }
  const packed = new Map();
  let columnX = PADDING;
  for (const rank of [...byRank.keys()].sort((a, b) => a - b)) {
    const column = byRank.get(rank).sort((a, b) => a[1].y - b[1].y || stableCompare(a[0], b[0]));
    for (let start = 0; start < column.length; start += MAX_ROWS_PER_COLUMN) {
      const band = column.slice(start, start + MAX_ROWS_PER_COLUMN);
      const width = Math.max(...band.map(([, position]) => position.width));
      let y = PADDING;
      for (const [id, position] of band) {
        packed.set(id, { ...position, x: columnX, y });
        y += position.height + ROW_GAP;
      }
      columnX += width + COLUMN_GAP;
    }
  }
  return packed;
}

// Cubic control polygon from the blocker's right edge to the blocked card's
// left edge; the outside lane keeps a back edge off the cards it spans.
function edgePoints(from, to) {
  const start = { x: from.x + from.width, y: from.y + from.height / 2 };
  const end = { x: to.x, y: to.y + to.height / 2 };
  const controlX =
    end.x - start.x < EDGE_LANE ? Math.min(start.x, end.x) - EDGE_LANE : (start.x + end.x) / 2;
  return [start, { x: controlX, y: start.y }, { x: controlX, y: end.y }, end];
}

export function layoutDagrBoard(graphData) {
  const { graph, nodes, edges, issues } = buildDagrGraph(graphData);
  if (!nodes.size) return { nodes, positions: new Map(), edges: [], issues, width: 0, height: 0 };

  const result = layout({
    graph,
    config: { nodeSize: (node) => node.attrs.size, nodeSep: ROW_GAP, rankSep: COLUMN_GAP },
  });
  const { bounds } = result;
  const dagrPositions = new Map();
  for (const [id, point] of result.nodes) {
    // Dagr reports node centres; the page's positions are top-left corners.
    dagrPositions.set(id, {
      x: point.y - bounds.y + PADDING - point.height / 2,
      y: point.x - bounds.x + PADDING - point.width / 2,
      width: point.height,
      height: point.width,
      kind: nodes.get(id).kind,
    });
  }
  const positions = packRankColumns(dagrPositions);
  const routedEdges = [];
  for (const edge of edges) {
    const from = positions.get(edge.blocker_id);
    const to = positions.get(edge.blocked_id);
    if (!from || !to) continue;
    routedEdges.push({ ...edge, points: edgePoints(from, to) });
  }
  let width = 0;
  let height = 0;
  for (const position of positions.values()) {
    width = Math.max(width, position.x + position.width);
    height = Math.max(height, position.y + position.height);
  }
  return {
    nodes,
    positions,
    edges: routedEdges,
    issues,
    width: width + PADDING,
    height: height + PADDING,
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
  const card = nodeCard(node);
  const gates = Array.isArray(node.pending_gates) ? node.pending_gates : [];
  const fieldText = (Array.isArray(card.fields) ? card.fields : [])
    .map((row) => (row && typeof row === "object" ? `${row.label} ${row.value}` : ""))
    .filter(Boolean)
    .join(". ");
  const estimate = estimateText(card);
  const group = svgElement("g", {
    class: "graph-node",
    role: "button",
    tabindex: "0",
    "data-item-id": id,
    "aria-label": `${card.title || node.title || id}. ${card.state_sentence || card.status_indicator || `${node.stage}, ${node.status}`}. ${fieldText}${estimate ? `. Estimates ${estimate}` : ""}.`,
  });
  if (node.readiness) group.setAttribute("data-work-state", node.readiness);
  if (card.tone) group.setAttribute("data-tone", card.tone);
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
  if (content.progress) {
    const barPercent = Math.max(
      0,
      Math.min(100, Number(content.progress.percent) || 0),
    );
    const label = svgElement("text", {
      x: position.x + 12,
      y: lineY + 2,
      class: "graph-progress-label",
    });
    label.textContent = `${content.progress.label || "progress"} · ${barPercent}%`;
    group.appendChild(label);
    lineY += 13;
    const trackWidth = Math.max(0, position.width - 24);
    group.appendChild(
      svgElement("rect", {
        x: position.x + 12,
        y: lineY,
        width: trackWidth,
        height: 6,
        rx: 3,
        class: "graph-progress-track",
      })
    );
    if (barPercent > 0) {
      group.appendChild(
        svgElement("rect", {
          x: position.x + 12,
          y: lineY,
          width: (trackWidth * barPercent) / 100,
          height: 6,
          rx: 3,
          class: `graph-progress-fill${content.progress.tone ? ` tone-${content.progress.tone}` : ""}`,
        })
      );
    }
    lineY += 12;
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

function appendSumCard(svg, node, position, kind) {
  const card = node.card && typeof node.card === "object" ? node.card : {};
  const group = svgElement("g", { class: `graph-node-${kind}`, "data-node-id": node.id });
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
  title.textContent = card.title || (kind === "drain" ? node.label || "Shipped" : `${node.label || node.id} · ${node.count ?? 0}`);
  group.appendChild(title);
  let lineY = position.y + 44;
  for (const row of Array.isArray(card.fields) ? card.fields : []) {
    if (!row || typeof row !== "object") continue;
    for (const line of wrapText(`${row.label}: ${row.value}`, 28)) {
      const meta = svgElement("text", { x: position.x + 12, y: lineY, class: "graph-node-meta" });
      meta.textContent = line;
      group.appendChild(meta);
      lineY += 16;
    }
  }
  if (card.evidence_note) {
    const noteLines = wrapText(card.evidence_note, 28);
    for (const [index, line] of noteLines.entries()) {
      const note = svgElement("text", { x: position.x + 12, y: lineY, class: "graph-node-holder" });
      note.textContent = index < noteLines.length - 1 ? `${line} ` : line;
      group.appendChild(note);
      lineY += 16;
    }
  }
  svg.appendChild(group);
}

function appendSource(svg, node, position) {
  appendSumCard(svg, node, position, "source");
}

function appendDrain(svg, node, position) {
  appendSumCard(svg, node, position, "drain");
}

function clampBoardZoom(value) {
  return Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, value));
}

// Fit both axes inside the viewport, never upscaling; 32px covers the box padding.
export function fitZoom(boardWidth, boardHeight, clientWidth, clientHeight) {
  if (!(boardWidth > 0) || !(boardHeight > 0) || !(clientWidth > 0) || !(clientHeight > 0)) return 1;
  return clampBoardZoom(Math.min((clientWidth - 32) / boardWidth, (clientHeight - 32) / boardHeight, 1));
}

function readBoardZoom(container) {
  const raw = Number(container.dataset && container.dataset.zoom);
  return Number.isFinite(raw) && raw > 0 ? clampBoardZoom(raw) : 1;
}

function applyBoardZoom(container, svg, board, value) {
  const zoom = clampBoardZoom(value);
  svg.setAttribute("width", board.width * zoom);
  svg.setAttribute("height", board.height * zoom);
  // FakeElement harnesses have no DOMStringMap; give them a plain object to persist into.
  const dataset = container.dataset || (container.dataset = {});
  dataset.zoom = String(zoom);
  dataset.boardWidth = String(board.width);
  dataset.boardHeight = String(board.height);
  dataset.graphScale = zoom < 0.6 ? "overview" : "detail";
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

  const onZoom = typeof options.onZoom === "function" ? options.onZoom : () => {};
  const setZoom = (value) => {
    const next = applyBoardZoom(container, svg, board, value);
    onZoom(next);
    return next;
  };
  const fit = () => {
    const next = setZoom(fitZoom(board.width, board.height, container.clientWidth, container.clientHeight));
    container.scrollLeft = 0;
    container.scrollTop = 0;
    return next;
  };
  container.graphControls = { fit, setZoom };
  setZoom(readBoardZoom(container));
  svg.addEventListener("wheel", (event) => {
    // metaKey counts as ctrl for Mac keyboards; plain wheel keeps its native scroll.
    if (!event.ctrlKey && !event.metaKey) return;
    if (!event.deltaY) return;
    event.preventDefault?.();
    const previous = readBoardZoom(container);
    const next = clampBoardZoom(previous * (event.deltaY < 0 ? ZOOM_STEP : 1 / ZOOM_STEP));
    if (next === previous) return;
    const rect = typeof svg.getBoundingClientRect === "function" ? svg.getBoundingClientRect() : null;
    const anchorX = rect && Number.isFinite(event.clientX) ? event.clientX - rect.left : null;
    const anchorY = rect && Number.isFinite(event.clientY) ? event.clientY - rect.top : null;
    setZoom(next);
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
    const [start, controlStart, controlEnd, end] = edge.points;
    const path = svgElement("path", {
      d: `M ${start.x} ${start.y} C ${controlStart.x} ${controlStart.y}, ${controlEnd.x} ${controlEnd.y}, ${end.x} ${end.y}`,
      class: baseClass,
      "data-blocker-id": edge.blocker_id,
      "data-blocked-id": edge.blocked_id,
      "marker-end": `url(#${markerId})`,
    });
    svg.appendChild(path);
    edgeElements.push({ element: path, baseClass, from: edge.blocker_id, to: edge.blocked_id });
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

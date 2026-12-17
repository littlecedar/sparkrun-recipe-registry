"""Dagr-backed work graph layout and SVG interaction checks using the system Node runtime."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


STATIC_DIR = Path(__file__).parents[1] / "autofactory" / "web" / "static"

NODE_TEST = r"""
import assert from "node:assert/strict";

// Imported before any DOM global exists: the module must not touch document at load time.
const { buildDagrGraph, fitZoom, layoutDagrBoard, measureCard, placementErrors, renderDagrBoard, renderPlacementWarning } = await import(__BOARD_URL__);

const src = (id, label, origin, count) => ({ id, kind: "source", label, source: origin, count });
const drain = { id: "drain:shipped", kind: "drain", label: "Shipped" };
const item = (id, extra = {}) => ({
  id,
  kind: "item",
  title: id,
  track: "production",
  stage: "fit_assessment",
  status: "queued",
  readiness: "ready",
  source: "operator",
  priority_tier: 10,
  estimate_h: 1,
  weight: 1,
  node_cost: 1,
  target_lane: "",
  active_lease: null,
  pending_gates: [],
  drain: { stage: "done", remaining_states: 4 },
  critical_path: { ids: [], hours: 1 },
  ...extra,
});
const flow = (blocker_id, blocked_id) => ({ blocker_id, blocked_id, kind: "flow" });
const blocker = (blocker_id, blocked_id) => ({ blocker_id, blocked_id, kind: "blocker" });

const SOURCES = [
  src("source:discovery", "Discovery", "discovery", 1),
  src("source:operator", "Operator", "operator", 2),
  src("source:maintenance", "Maintenance", "maintenance", 2),
];
const ITEMS = [
  item("disc-a", { source: "discovery", stage: "discovery", readiness: "shippable" }),
  item("op-blocker", { priority_tier: 4 }),
  item("op-blocked", { readiness: "blocked" }),
  item("maint-task", { source: "maintenance", track: "support", stage: "backlog", readiness: "blocked" }),
  item("support-research", { source: "maintenance", track: "support", stage: "researching" }),
];
const GRAPH_EDGES = [
  flow("source:discovery", "disc-a"),
  flow("source:operator", "op-blocker"),
  flow("source:operator", "op-blocked"),
  flow("source:maintenance", "maint-task"),
  flow("source:maintenance", "support-research"),
  blocker("op-blocker", "op-blocked"),
  flow("op-blocked", "drain:shipped"),
  blocker("support-research", "maint-task"),
  flow("maint-task", "drain:shipped"),
];
const payload = { nodes: [...SOURCES, drain, ...ITEMS], edges: GRAPH_EDGES };

const built = buildDagrGraph(payload);
assert.equal(built.nodes.size, 9);
assert.equal(built.edges.length, 9);
assert.deepEqual(built.issues, []);

const board = layoutDagrBoard(payload);
assert.equal(board.positions.size, 9);
assert.equal(board.edges.length, 9);
assert.deepEqual(board.issues, []);
for (const [id, position] of board.positions) {
  assert.ok(Number.isFinite(position.x) && Number.isFinite(position.y), id);
  assert.ok(Number.isFinite(position.width) && Number.isFinite(position.height), id);
}

// Sources form the leftmost column, items follow by blocker depth, and Shipped is right of every item.
const xOf = (id) => board.positions.get(id).x;
assert.ok(Math.max(...SOURCES.map((node) => xOf(node.id))) < Math.min(...ITEMS.map((node) => xOf(node.id))));
assert.ok(xOf("drain:shipped") > Math.max(...ITEMS.map((node) => xOf(node.id))));
assert.ok(xOf("disc-a") < xOf("op-blocked"));
assert.ok(xOf("support-research") < xOf("maint-task"));
assert.equal(xOf("op-blocker"), xOf("support-research"));

// Every card sits inside the canvas with the page's PAD gutter, and every route starts and ends on its card.
for (const position of board.positions.values()) {
  assert.ok(position.x >= 36 && position.y >= 36);
  assert.ok(position.x + position.width <= board.width - 36);
  assert.ok(position.y + position.height <= board.height - 36);
}
for (const edge of board.edges) {
  const from = board.positions.get(edge.blocker_id);
  const to = board.positions.get(edge.blocked_id);
  const first = edge.points[0];
  const last = edge.points[edge.points.length - 1];
  assert.ok(first.x >= from.x - 1 && first.x <= from.x + from.width + 1, edge.blocker_id);
  assert.ok(first.y >= from.y - 1 && first.y <= from.y + from.height + 1, edge.blocker_id);
  assert.ok(last.x >= to.x - 1 && last.x <= to.x + to.width + 1, edge.blocked_id);
  assert.ok(last.y >= to.y - 1 && last.y <= to.y + to.height + 1, edge.blocked_id);
}
// Edges are cubic control polygons anchored on the card borders, not Dagr routes.
const bent = board.edges.find((edge) => edge.blocker_id === "source:operator" && edge.blocked_id === "op-blocked");
assert.equal(bent.points.length, 4);

// Edge kinds are inferred when the payload omits them, and duplicate pairs collapse.
const inferred = buildDagrGraph({
  nodes: [src("source:operator", "Operator", "operator", 2), drain, item("a"), item("b")],
  edges: [
    { blocker_id: "source:operator", blocked_id: "a" },
    { blocker_id: "a", blocked_id: "b" },
    { blocker_id: "b", blocked_id: "drain:shipped" },
  ],
});
assert.deepEqual(inferred.edges.map((edge) => edge.kind), ["blocker", "flow", "flow"]);
const deduped = buildDagrGraph({ nodes: [...SOURCES, item("x")], edges: [flow("source:operator", "x"), flow("source:operator", "x")] });
assert.equal(deduped.edges.length, 1);

// Missing/duplicate ids and missing edge endpoints are reported, not thrown.
const broken = buildDagrGraph({
  nodes: [item("x"), item("x"), { title: "missing id" }, src("source:operator", "Operator", "operator", 1)],
  edges: [flow("source:operator", "x"), flow("x", "absent")],
});
assert.equal(broken.nodes.size, 2);
assert.equal(broken.edges.length, 1);
assert.match(broken.issues.join(" "), /duplicate IDs/);
assert.match(broken.issues.join(" "), /missing endpoint/);

const empty = layoutDagrBoard({ nodes: [], edges: [] });
assert.equal(empty.positions.size, 0);
assert.equal(empty.width, 0);
assert.deepEqual(empty.issues, []);

assert.deepEqual(measureCard(src("source:operator", "Operator", "operator", 1)), { width: 220, height: 96 });
assert.deepEqual(measureCard(drain), { width: 220, height: 96 });
const measured = measureCard(item("op-blocker"));
assert.equal(measured.width, 280);
assert.ok(measured.height >= 104);

class FakeElement {
  constructor(name) {
    this.name = name;
    this.children = [];
    this.attributes = new Map();
    this.listeners = new Map();
    this.style = {};
    this._text = "";
    this.scrollLeft = 0;
    this.scrollTop = 0;
  }
  set innerHTML(value) {
    if (value === "") {
      this.children = [];
      this._text = "";
    }
  }
  set textContent(value) {
    this._text = String(value);
    this.children = [];
  }
  get textContent() {
    return this._text + this.children.map((child) => child.textContent).join("");
  }
  appendChild(child) {
    this.children.push(child);
    return child;
  }
  setAttribute(name, value) {
    this.attributes.set(name, String(value));
  }
  getAttribute(name) {
    return this.attributes.get(name) ?? null;
  }
  addEventListener(name, callback) {
    const callbacks = this.listeners.get(name) || [];
    callbacks.push(callback);
    this.listeners.set(name, callbacks);
  }
  dispatch(name, event = {}) {
    for (const callback of [...(this.listeners.get(name) || [])]) {
      callback({ preventDefault() {}, stopPropagation() {}, ...event });
    }
  }
  focus() {
    globalThis.document.activeElement = this;
  }
  querySelectorAll(selector) {
    const found = [];
    const visit = (element) => {
      if (selector === "[data-item-id]" && element.getAttribute("data-item-id") !== null) found.push(element);
      for (const child of element.children) visit(child);
    };
    visit(this);
    return found;
  }
}

globalThis.document = {
  activeElement: null,
  createElement: (name) => new FakeElement(name),
  createElementNS: (_namespace, name) => new FakeElement(name),
};

const walk = (element) => [element, ...element.children.flatMap(walk)];
const classList = (element) => String(element.getAttribute("class") || "").split(/\s+/).filter(Boolean);
const byClassIn = (root, name) => walk(root).filter((element) => classList(element).includes(name));

const longTitle = "A complete research assessment title that is deliberately much longer than the old clipped label";
const container = new FakeElement("div");
const seen = { selected: "", actions: [], stopped: false };
const renderData = {
  nodes: [
    SOURCES[0],
    {
      ...SOURCES[1],
      estimate_h: 4,
      recorded_h: 1.25,
      recorded_usd: 0.3,
      card: {
        title: "Operator · 2",
        fields: [
          { label: "Items", value: "2" },
          { label: "Planned hours", value: "4h" },
          { label: "Recorded cost", value: "$0.30" },
        ],
        evidence_note: "Open an item for logs and receipts.",
        estimates: { time: "4h planned · 1.25h recorded", cost: "$0.30 recorded" },
      },
    },
    SOURCES[2],
    {
      ...drain,
      count: 2,
      window_days: 7,
      recorded_usd: 0.2,
      card: {
        title: "Shipped",
        fields: [
          { label: "Shipped items", value: "2" },
          { label: "Window", value: "last 7 days" },
        ],
        evidence_note: "Open an item for logs and receipts.",
        estimates: { time: "2h planned", cost: "$0.20 recorded" },
      },
    },
    item("disc-a", { source: "discovery", stage: "discovery", readiness: "shippable" }),
    item("op-blocker", { priority_tier: 4 }),
    item("op-blocked", { readiness: "blocked" }),
    item("maint-task", { source: "maintenance", track: "support", stage: "backlog", readiness: "blocked" }),
    item("support-research", {
      source: "maintenance",
      track: "support",
      stage: "researching",
      title: longTitle,
      critical_path: { ids: ["far-blocker", "direct-blocker"], hours: 9.5 },
      active_lease: { holder: "operator", node_ids: ["node-31", "node-32"] },
      pending_gates: [{ gate_type: "post_fit" }],
      card: {
        title: "Card title for support research",
        status_indicator: "ready · researching",
        fields: [
          { label: "Track", value: "support" },
          { label: "Lane", value: "no lane" },
          { label: "Estimate", value: "2h" },
          { label: "Critical path", value: "far-blocker → direct-blocker (9.5h)" },
        ],
        estimates: { time: "2h planned · 0.5h recorded", cost: "$0.10 recorded" },
        evidence_note: "Open the item for logs and receipts.",
        notes: ["Active lease · operator · node-31, node-32", "Pending gates: post_fit"],
        tone: "running",
        progress: { label: "1 of 4 steps done · now at research", percent: 25, tone: "queued" },
      },
    }),
    item("op-blocked"),
    { title: "missing id" },
  ],
  edges: [...GRAPH_EDGES, flow("op-blocked", "absent")],
};
renderDagrBoard(container, renderData, {
  onSelectItem: (id) => {
    seen.selected = id;
  },
  onAction: (id, action) => {
    seen.actions.push([id, action]);
  },
});

const byClass = (name) => byClassIn(container, name);
const cardOf = (id) => byClass("graph-node").find((element) => element.getAttribute("data-item-id") === id);
const actionNames = (id) =>
  byClass("graph-action")
    .filter((element) => element.getAttribute("data-item-id") === id)
    .map((element) => element.getAttribute("data-action"));

assert.equal(byClass("graph-node").length, 5);
assert.equal(byClass("graph-node-source").length, 3);
assert.equal(byClass("graph-node-drain").length, 1);
for (const group of [...byClass("graph-node-source"), ...byClass("graph-node-drain")]) {
  assert.equal(walk(group).filter((element) => classList(element).includes("graph-action")).length, 0);
}

assert.deepEqual(actionNames("disc-a"), ["inspect", "promote", "kill"]);
assert.deepEqual(actionNames("support-research"), ["inspect", "advance", "retry", "park", "cancel", "kill"]);
assert.deepEqual(actionNames("op-blocked"), ["inspect", "retry", "park", "cancel", "kill"]);
assert.equal(cardOf("support-research").getAttribute("tabindex"), "0");
assert.match(cardOf("support-research").getAttribute("aria-label"), /Card title for support research/);

assert.match(container.textContent, /Discovery · 1/);
assert.match(container.textContent, /Operator · 2/);
assert.match(container.textContent, /Maintenance · 2/);
assert.match(container.textContent, /Shipped/);
assert.match(container.textContent, /ready · researching/);
assert.equal(cardOf("disc-a").getAttribute("data-work-state"), "shippable");
assert.equal(cardOf("op-blocked").getAttribute("data-work-state"), "blocked");
assert.equal(cardOf("support-research").getAttribute("data-work-state"), "ready");
assert.match(cardOf("op-blocked").getAttribute("aria-label"), /blocked/);
assert.equal(byClass("graph-state-bar").length, 5);
assert.match(container.textContent, /Origin: technical support · no lane/);
assert.match(container.textContent, /tier 10/);
const progressLabel = walk(cardOf("support-research")).find((element) =>
  classList(element).includes("graph-progress-label"),
);
assert.ok(progressLabel, "progress label drawn");
assert.match(progressLabel.textContent, /1 of 4 steps done · now at research · 25%/);
const progressFill = walk(cardOf("support-research")).find((element) =>
  classList(element).includes("graph-progress-fill"),
);
assert.ok(progressFill, "progress fill drawn");
assert.ok(Number(progressFill.getAttribute("width")) > 0);
assert.equal(cardOf("support-research").getAttribute("data-tone"), "running");
assert.match(container.textContent, /Weight: 1 · requested: 1 node/);
assert.match(container.textContent, /Critical path: far-blocker/);
assert.match(container.textContent, /Card title for support research/);
assert.match(container.textContent, /Track: support/);
assert.match(container.textContent, /Estimate: 2h planned · 0.5h recorded/);
assert.match(cardOf("support-research").getAttribute("aria-label"), /Estimates 2h planned/);
assert.match(container.textContent, /Items: 2/);
assert.match(container.textContent, /Planned hours: 4h/);
assert.match(container.textContent, /Open an item for logs and receipts/);
assert.match(container.textContent, /Shipped items: 2/);
assert.match(container.textContent, /direct-blocker/);
assert.match(container.textContent, /\(9\.5h\)/);
assert.match(container.textContent, /Active lease · operator/);
assert.match(container.textContent, /Pending gate/);
assert.match(container.textContent, /duplicate IDs/);
assert.match(container.textContent, /missing endpoint/);

const edgeBetween = (from, to) =>
  byClass("graph-edge").find(
    (element) => element.getAttribute("data-blocker-id") === from && element.getAttribute("data-blocked-id") === to
  );
assert.equal(byClass("graph-edge").length, GRAPH_EDGES.length);
assert.equal(edgeBetween("source:operator", "op-blocked").name, "path");
assert.match(edgeBetween("source:operator", "op-blocked").getAttribute("d"), /^M -?[\d.]+ -?[\d.]+ C /);
assert.ok(classList(edgeBetween("source:operator", "op-blocked")).includes("graph-edge-flow"));
assert.ok(classList(edgeBetween("op-blocked", "drain:shipped")).includes("graph-edge-flow"));
assert.ok(!classList(edgeBetween("op-blocker", "op-blocked")).includes("graph-edge-flow"));
assert.equal(edgeBetween("op-blocker", "drain:shipped"), undefined);

const retry = byClass("graph-action").find(
  (element) => element.getAttribute("data-item-id") === "support-research" && element.getAttribute("data-action") === "retry"
);
retry.dispatch("click", {
  stopPropagation() {
    seen.stopped = true;
  },
});
assert.deepEqual(seen.actions, [["support-research", "retry"]]);
assert.equal(seen.selected, "");
assert.ok(seen.stopped);

cardOf("support-research").dispatch("keydown", { key: "Enter" });
assert.equal(seen.selected, "support-research");

container.scrollLeft = 73;
container.scrollTop = 19;
cardOf("support-research").focus();
const updatedData = {
  ...renderData,
  nodes: renderData.nodes.map((node) => (node.id === "support-research" ? { ...node, weight: 2 } : node)),
};
renderDagrBoard(container, updatedData, {
  onSelectItem: (id) => {
    seen.selected = id;
  },
  onAction: (id, action) => {
    seen.actions.push([id, action]);
  },
});
assert.equal(document.activeElement.getAttribute("data-item-id"), "support-research");
assert.ok(classList(document.activeElement).includes("graph-node"));
assert.equal(container.scrollLeft, 73);
assert.equal(container.scrollTop, 19);

// Plain wheel keeps its native scroll: no preventDefault, no zoom change.
const svgOf = (root) => walk(root).find((element) => element.name === "svg");
const svgNode = svgOf(container);
assert.ok(svgNode);
const baseWidth = Number(svgNode.getAttribute("width"));
const baseHeight = Number(svgNode.getAttribute("height"));
const baseZoom = container.dataset.zoom;
let prevented = 0;
svgNode.dispatch("wheel", {
  deltaY: -100,
  preventDefault() {
    prevented += 1;
  },
});
assert.equal(prevented, 0);
assert.equal(Number(svgNode.getAttribute("width")), baseWidth);
assert.equal(Number(svgNode.getAttribute("height")), baseHeight);
assert.equal(container.dataset.zoom, baseZoom);

// Ctrl+wheel zooms: scales the SVG, clamps at 2.5x, and survives a re-render via the container.
svgNode.dispatch("wheel", { deltaY: -100, ctrlKey: true });
assert.ok(Number(svgNode.getAttribute("width")) > baseWidth);
assert.ok(Math.abs(Number(container.dataset.zoom) - 1.1) < 1e-6);
for (let step = 0; step < 40; step += 1) svgNode.dispatch("wheel", { deltaY: -100, ctrlKey: true });
assert.ok(Math.abs(Number(svgNode.getAttribute("width")) - baseWidth * 2.5) < 1e-6);
assert.ok(Math.abs(Number(container.dataset.zoom) - 2.5) < 1e-6);

renderDagrBoard(container, renderData, {});
const persistedSvg = svgOf(container);
assert.ok(Math.abs(Number(persistedSvg.getAttribute("width")) - baseWidth * 2.5) < 1e-6);

// Drag pans the scroll container; the drag ends on pointerup.
container.scrollLeft = 100;
container.scrollTop = 50;
persistedSvg.dispatch("pointerdown", { clientX: 200, clientY: 200, button: 0 });
persistedSvg.dispatch("pointermove", { clientX: 150, clientY: 180 });
assert.equal(container.scrollLeft, 150);
assert.equal(container.scrollTop, 70);
persistedSvg.dispatch("pointerup", {});
persistedSvg.dispatch("pointermove", { clientX: 0, clientY: 0 });
assert.equal(container.scrollLeft, 150);

// A rank taller than five nodes wraps into top-aligned bands instead of one column.
const countedItems = Array.from({ length: 30 }, (_, index) => item(`count-${index}`, { title: "Counted item" }));
const countedPayload = {
  nodes: [...SOURCES, drain, ...countedItems],
  edges: [
    ...countedItems.map((node) => flow("source:operator", node.id)),
    ...countedItems.map((node) => flow(node.id, "drain:shipped")),
  ],
};
const countedBoard = layoutDagrBoard(countedPayload);
const itemColumns = new Map();
for (const position of countedBoard.positions.values()) {
  if (position.kind !== "item") continue;
  const column = Math.round(position.x);
  itemColumns.set(column, (itemColumns.get(column) || 0) + 1);
}
assert.equal(itemColumns.size, 6);
assert.ok(Math.max(...itemColumns.values()) <= 5);
assert.equal([...itemColumns.values()].reduce((total, count) => total + count, 0), 30);
assert.equal(Math.min(...SOURCES.map((node) => countedBoard.positions.get(node.id).y)), 36);
const countedCard = measureCard(countedItems[0]);
assert.equal(countedBoard.height, countedCard.height * 5 + 22 * 4 + 72);

// Edges are anchored on the packed cards, not on Dagr's pre-wrap route points.
for (const edge of countedBoard.edges) {
  const from = countedBoard.positions.get(edge.blocker_id);
  const to = countedBoard.positions.get(edge.blocked_id);
  assert.equal(edge.points.length, 4);
  assert.equal(edge.points[0].x, from.x + from.width);
  assert.equal(edge.points[0].y, from.y + from.height / 2);
  assert.equal(edge.points[3].x, to.x);
  assert.equal(edge.points[3].y, to.y + to.height / 2);
}

// Fit scales both axes into the graph box, never upscales, and clamps at 0.35.
assert.ok(Math.abs(fitZoom(3532, 1253, 1398, 646) - 0.3867) < 0.001);
assert.equal(fitZoom(3532, 1253, 1238, 516), 0.35);
assert.equal(fitZoom(400, 300, 1398, 646), 1);
assert.equal(fitZoom(0, 0, 1398, 646), 1);

// First render is 100%, not a fit; Fit applies the viewport scale and resets scroll.
const fitContainer = new FakeElement("div");
fitContainer.clientWidth = 400;
fitContainer.clientHeight = 300;
renderDagrBoard(fitContainer, renderData, {});
const fitBoard = layoutDagrBoard(renderData);
assert.equal(fitContainer.dataset.zoom, "1");
assert.equal(Number(svgOf(fitContainer).getAttribute("width")), fitBoard.width);
fitContainer.scrollLeft = 50;
fitContainer.scrollTop = 20;
const expectedFit = fitZoom(fitBoard.width, fitBoard.height, 400, 300);
assert.equal(fitContainer.graphControls.fit(), expectedFit);
assert.ok(Math.abs(Number(svgOf(fitContainer).getAttribute("width")) - fitBoard.width * expectedFit) < 1e-6);
assert.equal(fitContainer.scrollLeft, 0);
assert.equal(fitContainer.scrollTop, 0);
assert.equal(fitContainer.dataset.graphScale, "overview");

// The fitted zoom survives an SSE re-render through the container dataset.
renderDagrBoard(fitContainer, renderData, {});
assert.equal(fitContainer.dataset.zoom, String(expectedFit));
assert.ok(Math.abs(Number(svgOf(fitContainer).getAttribute("width")) - fitBoard.width * expectedFit) < 1e-6);

// A ctrl+wheel step continues from the fitted scale, not a stale pre-fit zoom.
svgOf(fitContainer).dispatch("wheel", { deltaY: -100, ctrlKey: true });
assert.ok(Math.abs(Number(fitContainer.dataset.zoom) - expectedFit * 1.1) < 1e-6);
assert.equal(fitContainer.dataset.graphScale, "overview");

assert.equal(fitContainer.graphControls.setZoom(1), 1);
assert.equal(fitContainer.dataset.graphScale, "detail");

// {classic:true} delegates to graph.js: no readiness styling attributes survive.
const classicContainer = new FakeElement("div");
renderDagrBoard(classicContainer, renderData, { classic: true });
assert.ok(byClassIn(classicContainer, "graph-node").length > 0);
assert.equal(byClassIn(classicContainer, "graph-state-bar").length, 0);
assert.equal(
  walk(classicContainer).filter((element) => element.getAttribute("data-work-state") !== null).length,
  0
);
assert.doesNotMatch(classicContainer.textContent, /readiness:/);

// Empty and item-less payloads delegate to graph.js, including its note and skeleton.
const emptyContainer = new FakeElement("div");
renderDagrBoard(emptyContainer, { nodes: [], edges: [] });
assert.match(emptyContainer.textContent, /No work items yet/);
assert.equal(byClassIn(emptyContainer, "graph-action").length, 0);

const skeleton = new FakeElement("div");
renderDagrBoard(skeleton, { nodes: [...SOURCES, drain], edges: [] }, {});
assert.equal(byClassIn(skeleton, "graph-node-source").length, 3);
assert.equal(byClassIn(skeleton, "graph-node-drain").length, 1);
assert.match(skeleton.textContent, /No work items yet/);
assert.equal(byClassIn(skeleton, "graph-action").length, 0);

// A blocked node carrying a waiting gate offers "Open gate" and says why in plain words.
const gatedNode = item("gated-node", {
  readiness: "blocked",
  stage: "pre_production",
  waiting_gate: {
    id: "gate-1",
    gate_type: "failure_triage",
    status: "waiting",
    href: "/board/support/#gate-gate-1",
  },
  wait_reason: "Waiting on the failure triage — the factory is handling it (waiting).",
});
const gatedContainer = new FakeElement("div");
renderDagrBoard(gatedContainer, {
  nodes: [src("source:operator", "Operator", "operator", 1), gatedNode, drain],
  edges: [flow("source:operator", "gated-node"), flow("gated-node", "drain:shipped")],
});
const gatedActions = [...byClassIn(gatedContainer, "graph-action")]
  .filter((element) => element.getAttribute("data-item-id") === "gated-node")
  .map((element) => element.getAttribute("data-action"));
assert.ok(gatedActions.includes("gate"), gatedActions.join(","));
assert.match(gatedContainer.textContent, /Open gate/);
assert.match(gatedContainer.textContent, /Waiting on the failure triage/);
assert.match(gatedContainer.textContent, /pre-production/);
assert.doesNotMatch(gatedContainer.textContent, /pre_production/);

// An item the builder routes with the derived source->drain path renders as a node.
const derivedPayload = {
  nodes: [...SOURCES, drain, item("derived-task")],
  edges: [flow("source:operator", "derived-task"), flow("derived-task", "drain:shipped")],
};
const derivedBoard = layoutDagrBoard(derivedPayload);
assert.ok(derivedBoard.positions.get("derived-task"));
const derivedContainer = new FakeElement("div");
renderDagrBoard(derivedContainer, derivedPayload, {});
assert.equal(byClassIn(derivedContainer, "graph-node").length, 1);
assert.equal(byClassIn(derivedContainer, "graph-edge").length, 2);
assert.equal(placementErrors(derivedPayload).length, 0);

// A reported placement error is a system error banner naming ids and the repair,
// never a neutral list of cards.
const placementErrorsValue = placementErrors({
  unreachable: [
    {
      item_id: "lost-task",
      title: "Lost task",
      reason: "the item row has no id usable as a graph node",
      action: "repair the row's id, then re-run autofactory health",
    },
    {
      item_id: "stuck-task",
      title: "Stuck task",
      reason: "the row names a track with no source node",
      action: "derive a source from the item row, then re-run autofactory health",
    },
  ],
});
assert.deepEqual(placementErrorsValue.map((row) => row.id), ["lost-task", "stuck-task"]);
assert.equal(placementErrorsValue[0].reason, "the item row has no id usable as a graph node");
assert.equal(placementErrorsValue[0].action, "repair the row's id, then re-run autofactory health");
const warning = new FakeElement("div");
warning.hidden = true;
renderPlacementWarning(warning, placementErrorsValue);
assert.equal(warning.hidden, false);
assert.match(warning.textContent, /failed to place 2 task\(s\)/);
assert.match(warning.textContent, /lost-task/);
assert.match(warning.textContent, /Stuck task/);
assert.match(warning.textContent, /no id usable as a graph node/);
assert.match(warning.textContent, /Repair: repair the row's id/);
assert.match(warning.textContent, /derive a source from the item row/);
assert.equal(byClassIn(warning, "card-placement").length, 0);
assert.equal(byClassIn(warning, "card").length, 0);

// Empty placement report -> no banner at all.
const clearWarning = new FakeElement("div");
clearWarning.hidden = false;
renderPlacementWarning(clearWarning, placementErrors(derivedPayload));
assert.equal(clearWarning.hidden, true);
assert.equal(clearWarning.textContent, "");
"""


@unittest.skipUnless(shutil.which("node"), "system Node.js runtime is unavailable")
class DagrBoardTests(unittest.TestCase):
    def test_dagr_layout_and_svg_actions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "static"
            shutil.copytree(STATIC_DIR, target)
            (target / "package.json").write_text('{"type":"module"}', encoding="utf-8")
            script = NODE_TEST.replace("__BOARD_URL__", repr((target / "board-dagr.js").as_uri()))
            result = subprocess.run(
                ["node", "--input-type=module", "-e", script],
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()

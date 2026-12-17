"""Focused source -> work -> Shipped graph layout and SVG interaction checks using the system Node runtime."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import unittest


GRAPH_JS = Path(__file__).parents[1] / "autofactory" / "web" / "static" / "graph.js"

NODE_TEST = r"""
import assert from "node:assert/strict";
import fs from "node:fs";

const source = fs.readFileSync(__GRAPH_PATH__, "utf8");
const { layoutWorkGraph, renderWorkGraph } = await import(
  `data:text/javascript;base64,${Buffer.from(source).toString("base64")}`
);

const src = (id, label, origin, count) => ({ id, kind: "source", label, source: origin, count });
const drain = { id: "drain:shipped", kind: "drain", label: "Shipped" };
const item = (id, extra = {}) => ({
  id,
  kind: "item",
  title: id,
  track: "production",
  stage: "fit_assessment",
  status: "queued",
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
  item("disc-a", { source: "discovery", stage: "discovery" }),
  item("op-blocker", { priority_tier: 4 }),
  item("op-blocked"),
  item("maint-task", { source: "maintenance", track: "support", stage: "backlog" }),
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

const layout = layoutWorkGraph({ nodes: [...SOURCES, drain, ...ITEMS], edges: GRAPH_EDGES });
const positions = layout.positions;
assert.equal(positions.size, 9);
for (const node of [...SOURCES, drain, ...ITEMS]) {
  const position = positions.get(node.id);
  assert.ok(position, node.id);
  assert.ok(Number.isFinite(position.x) && Number.isFinite(position.y), node.id);
  assert.ok(Number.isFinite(position.width) && Number.isFinite(position.height), node.id);
}
assert.deepEqual([...layout.sourceIds].sort(), ["source:discovery", "source:maintenance", "source:operator"]);
assert.equal(layout.drainId, "drain:shipped");

// Sources form the leftmost column, items follow by blocker depth, and Shipped is right of every item.
const sourceXs = SOURCES.map((node) => positions.get(node.id).x);
const itemXs = ITEMS.map((node) => positions.get(node.id).x);
const drainX = positions.get(drain.id).x;
assert.ok(Math.max(...sourceXs) < Math.min(...itemXs));
assert.ok(drainX > Math.max(...itemXs));
assert.ok(positions.get("disc-a").x < positions.get("op-blocked").x);
assert.ok(positions.get("support-research").x < positions.get("maint-task").x);
// Same-rank cards stack in source order (operator before maintenance).
assert.equal(positions.get("op-blocker").x, positions.get("support-research").x);
assert.ok(positions.get("op-blocker").y < positions.get("support-research").y);

// Every item carries one inbound flow edge; only leaves flow into the drain.
const hasEdge = (from, to, kind) =>
  layout.edges.some((edge) => edge.blocker_id === from && edge.blocked_id === to && edge.kind === kind);
for (const node of ITEMS) {
  assert.ok(layout.edges.some((edge) => edge.blocked_id === node.id && edge.kind === "flow"), node.id);
}
assert.ok(hasEdge("source:operator", "op-blocked", "flow"));
assert.ok(hasEdge("op-blocked", "drain:shipped", "flow"));
assert.ok(hasEdge("op-blocker", "op-blocked", "blocker"));
assert.ok(!layout.edges.some((edge) => edge.blocker_id === "op-blocker" && edge.blocked_id === "drain:shipped"));
assert.deepEqual(layout.issues, []);

// A corrupt cycle is placed in the last column with a warning instead of throwing.
const cyclic = layoutWorkGraph({
  nodes: [src("source:operator", "Operator", "operator", 2), drain, item("a"), item("b"), item("c")],
  edges: [flow("source:operator", "a"), blocker("a", "b"), blocker("b", "a"), blocker("b", "c")],
});
assert.ok(cyclic.cyclicNodeIds.has("a"));
assert.ok(cyclic.cyclicNodeIds.has("b"));
assert.match(cyclic.issues.join(" "), /cycle detected/i);
for (const position of cyclic.positions.values()) {
  assert.ok(Number.isFinite(position.x) && Number.isFinite(position.y));
}

// Missing/duplicate ids and missing edge endpoints are reported, not thrown.
const broken = layoutWorkGraph({
  nodes: [item("x"), item("x"), { title: "missing id" }, src("source:operator", "Operator", "operator", 1)],
  edges: [flow("source:operator", "x"), flow("x", "absent")],
});
assert.match(broken.issues.join(" "), /duplicate IDs/);
assert.match(broken.issues.join(" "), /missing endpoint/);

const empty = layoutWorkGraph({ nodes: [], edges: [] });
assert.equal(empty.positions.size, 0);
assert.deepEqual(empty.issues, []);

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
    ...SOURCES,
    drain,
    item("disc-a", { source: "discovery", stage: "discovery" }),
    item("op-blocker", { priority_tier: 4 }),
    item("op-blocked"),
    item("maint-task", { source: "maintenance", track: "support", stage: "backlog" }),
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
        status_indicator: "state: researching · queued",
        fields: [
          { label: "Track", value: "support" },
          { label: "Critical path", value: "far-blocker → direct-blocker (9.5h)" },
        ],
        estimates: { time: "2h planned", cost: "$0.10 recorded" },
        notes: ["Active lease · operator · node-31, node-32", "Pending gates: post_fit"],
      },
    }),
    item("op-blocked"),
    { title: "missing id" },
  ],
  edges: [...GRAPH_EDGES, flow("op-blocked", "absent")],
};
renderWorkGraph(container, renderData, {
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
assert.match(container.textContent, /state: researching/);
assert.match(container.textContent, /Origin: support · no lane · tier 10/);
assert.match(container.textContent, /Weight: 1 · requested: 1 node/);
assert.match(container.textContent, /Critical path: far-blocker/);
assert.match(container.textContent, /Card title for support research/);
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
  nodes: renderData.nodes.map((node) =>
    node.id === "support-research" ? { ...node, weight: 2 } : node
  ),
};
renderWorkGraph(container, updatedData, {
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

// Empty graphs render a note instead of throwing; sources/drain survive a graph with no items.
const emptyContainer = new FakeElement("div");
renderWorkGraph(emptyContainer, { nodes: [], edges: [] });
assert.match(emptyContainer.textContent, /No work items yet/);

const skeleton = new FakeElement("div");
renderWorkGraph(skeleton, { nodes: [...SOURCES, drain], edges: [] }, {});
assert.equal(byClassIn(skeleton, "graph-node-source").length, 3);
assert.equal(byClassIn(skeleton, "graph-node-drain").length, 1);
assert.match(skeleton.textContent, /No work items yet/);
assert.equal(byClassIn(skeleton, "graph-action").length, 0);
"""


@unittest.skipUnless(shutil.which("node"), "system Node.js runtime is unavailable")
class WorkGraphTests(unittest.TestCase):
    def test_source_to_shipped_layout_and_svg_actions(self) -> None:
        script = NODE_TEST.replace("__GRAPH_PATH__", repr(str(GRAPH_JS)))
        result = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()

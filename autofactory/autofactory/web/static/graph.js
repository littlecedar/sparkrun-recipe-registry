// Unified source -> work -> Shipped SVG graph: origin nodes feed item cards, blockers
// chain them, and leaf items drain into Shipped (zero external dependencies).

const SVG_NS = "http://www.w3.org/2000/svg";
const CARD_WIDTH = 280;
const SOURCE_WIDTH = 220;
const SOURCE_HEIGHT = 96;
const SOURCE_SPACING = 116;
const DRAIN_WIDTH = 220;
const DRAIN_HEIGHT = 96;
const COLUMN_GAP = 100;
const ROW_GAP = 22;
const PADDING = 36;
const CHARS_PER_LINE = 36;
const BUTTON_HEIGHT = 20;
const BUTTON_GAP = 6;
const BUTTON_PAD = 12;
const BUTTON_CHAR_WIDTH = 6;
const SOURCE_ORDER = { discovery: 0, operator: 1, maintenance: 2 };
const BUTTON_LABELS = {
  inspect: "Inspect",
  promote: "Promote",
  advance: "Advance",
  retry: "Retry",
  park: "Park",
  cancel: "Cancel",
  kill: "Axe",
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

function nodeWidth(node) {
  return node.kind === "source" ? SOURCE_WIDTH : node.kind === "drain" ? DRAIN_WIDTH : CARD_WIDTH;
}

function isTerminal(node) {
  return node.stage === "done" || node.stage === "retired";
}

function actionsFor(node) {
  const budget = node && node.card && node.card.budget_editor ? ["budget"] : [];
  if (isTerminal(node)) return ["inspect"];
  if (node.track === "discovery") {
    return ["inspect", "promote", "kill", ...budget];
  }
  if (node.track === "production") {
    return node.stage === "discovery"
      ? ["inspect", "promote", "kill", ...budget]
      : ["inspect", "retry", "park", "cancel", "kill", ...budget];
  }
  return ["inspect", "advance", "retry", "park", "cancel", "kill", ...budget];
}

function fallbackCard(node) {
  const critical = node.critical_path || {};
  const criticalIds = Array.isArray(critical.ids) ? critical.ids : [];
  const drain = node.drain || {};
  const fields = [
    { label: "Origin", value: `${node.track} · ${node.target_lane || "no lane"} · tier ${node.priority_tier ?? "—"}` },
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
  if (node.active_lease) {
    const hosts = Array.isArray(node.active_lease.node_ids) ? node.active_lease.node_ids.join(", ") : "unknown nodes";
    notes.push(`Active lease · ${node.active_lease.holder || "unknown holder"} · ${hosts}`);
  }
  const gates = Array.isArray(node.pending_gates) ? node.pending_gates : [];
  if (gates.length) {
    notes.push(`Pending gate${gates.length === 1 ? "" : "s"}: ${gates.map((gate) => gate.gate_type).join(", ")}`);
  }
  return {
    title: node.title || node.id,
    status_indicator: `state: ${node.stage} · ${node.status}`,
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
  return [estimates.time, estimates.cost]
    .filter((value) => value && !String(value).startsWith("No "))
    .join(" · ");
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

  const buttonRow = actions.length ? 8 + BUTTON_HEIGHT : 0;
  const height = Math.max(
    104,
    23 + title.length * 18 + 2 + (state.length + details.length + holders.length) * 16 + buttonRow + 8
  );
  return { title, state, details, holders, height };
}

function sourceOrder(node) {
  return SOURCE_ORDER[node.source] ?? 3;
}

function itemSortKey(a, b) {
  return (
    sourceOrder(a) - sourceOrder(b) ||
    (a.priority_tier ?? 99) - (b.priority_tier ?? 99) ||
    (a.weight ?? 0) - (b.weight ?? 0) ||
    stableCompare(a.id, b.id)
  );
}

function clamp(value, low, high) {
  return Math.min(Math.max(value, low), Math.max(low, high));
}

function stronglyConnectedComponents(nodes, edges) {
  const adjacency = new Map(nodes.map((node) => [node.id, []]));
  for (const edge of edges) adjacency.get(edge.blocker_id).push(edge.blocked_id);
  for (const children of adjacency.values()) children.sort(stableCompare);

  let nextIndex = 0;
  const indices = new Map();
  const lowLinks = new Map();
  const stack = [];
  const onStack = new Set();
  const result = [];

  function visit(id) {
    indices.set(id, nextIndex);
    lowLinks.set(id, nextIndex);
    nextIndex += 1;
    stack.push(id);
    onStack.add(id);

    for (const child of adjacency.get(id) || []) {
      if (!indices.has(child)) {
        visit(child);
        lowLinks.set(id, Math.min(lowLinks.get(id), lowLinks.get(child)));
      } else if (onStack.has(child)) {
        lowLinks.set(id, Math.min(lowLinks.get(id), indices.get(child)));
      }
    }

    if (lowLinks.get(id) === indices.get(id)) {
      const members = [];
      let member;
      do {
        member = stack.pop();
        onStack.delete(member);
        members.push(member);
      } while (member !== id);
      members.sort(stableCompare);
      result.push(members);
    }
  }

  for (const node of nodes.slice().sort((a, b) => stableCompare(a.id, b.id))) {
    if (!indices.has(node.id)) visit(node.id);
  }
  return result;
}

export function layoutWorkGraph(graphData) {
  const issues = [];
  const uniqueNodes = new Map();
  let invalidNodes = 0;
  for (const raw of Array.isArray(graphData?.nodes) ? graphData.nodes : []) {
    const id = itemId(raw);
    if (!id || uniqueNodes.has(id)) {
      invalidNodes += 1;
      continue;
    }
    uniqueNodes.set(id, { ...raw, id, kind: nodeKind(raw) });
  }
  if (invalidNodes) issues.push(`Ignored ${invalidNodes} node record${invalidNodes === 1 ? "" : "s"} with missing or duplicate IDs.`);

  const edges = [];
  const edgeKeys = new Set();
  let invalidEdges = 0;
  for (const raw of Array.isArray(graphData?.edges) ? graphData.edges : []) {
    const blockerId = String(raw?.blocker_id ?? "");
    const blockedId = String(raw?.blocked_id ?? "");
    if (!uniqueNodes.has(blockerId) || !uniqueNodes.has(blockedId)) {
      invalidEdges += 1;
      continue;
    }
    const key = `${blockerId}\u0000${blockedId}`;
    if (edgeKeys.has(key)) continue;
    edgeKeys.add(key);
    let kind = raw?.kind;
    if (kind !== "flow" && kind !== "blocker") {
      kind =
        uniqueNodes.get(blockerId).kind === "source" || uniqueNodes.get(blockedId).kind === "drain" ? "flow" : "blocker";
    }
    edges.push({ blocker_id: blockerId, blocked_id: blockedId, kind });
  }
  if (invalidEdges) issues.push(`Ignored ${invalidEdges} dependency edge${invalidEdges === 1 ? "" : "s"} with a missing endpoint.`);
  edges.sort((a, b) => stableCompare(a.blocker_id, b.blocker_id) || stableCompare(a.blocked_id, b.blocked_id));

  const outgoing = new Map([...uniqueNodes.keys()].map((id) => [id, []]));
  const indegree = new Map([...uniqueNodes.keys()].map((id) => [id, 0]));
  for (const edge of edges) {
    outgoing.get(edge.blocker_id).push(edge.blocked_id);
    indegree.set(edge.blocked_id, indegree.get(edge.blocked_id) + 1);
  }
  for (const children of outgoing.values()) children.sort(stableCompare);

  const ranks = new Map([...uniqueNodes.keys()].map((id) => [id, 0]));
  const visited = new Set();
  const queue = [...indegree.entries()]
    .filter(([, degree]) => degree === 0)
    .map(([id]) => id)
    .sort(stableCompare);
  let maxRank = 0;
  while (queue.length) {
    const id = queue.shift();
    visited.add(id);
    maxRank = Math.max(maxRank, ranks.get(id));
    for (const child of outgoing.get(id)) {
      ranks.set(child, Math.max(ranks.get(child), ranks.get(id) + 1));
      indegree.set(child, indegree.get(child) - 1);
      if (indegree.get(child) === 0) queue.push(child);
    }
  }

  const cyclicNodeIds = new Set();
  if (visited.size < uniqueNodes.size) {
    for (const members of stronglyConnectedComponents([...uniqueNodes.values()], edges)) {
      if (members.length > 1 || edges.some((edge) => edge.blocker_id === members[0] && edge.blocked_id === members[0])) {
        for (const id of members) cyclicNodeIds.add(id);
      }
    }
    for (const id of uniqueNodes.keys()) if (!visited.has(id)) ranks.set(id, maxRank);
    const count = uniqueNodes.size - visited.size;
    issues.push(
      `Dependency cycle detected; ${count} node${count === 1 ? "" : "s"} could not be ordered and were placed in the last column with a warning style.`
    );
  }

  const allNodes = [...uniqueNodes.values()];
  const sourceNodes = allNodes
    .filter((node) => node.kind === "source")
    .sort((a, b) => sourceOrder(a) - sourceOrder(b) || stableCompare(a.id, b.id));
  const itemNodes = allNodes.filter((node) => node.kind === "item");
  const drainNode = allNodes.find((node) => node.kind === "drain");
  const sourceIds = sourceNodes.map((node) => node.id);
  const drainId = drainNode ? drainNode.id : "";

  if (drainNode) {
    const itemRanks = itemNodes.map((node) => ranks.get(node.id));
    const lastItemRank = itemRanks.length ? Math.max(...itemRanks) : sourceNodes.length ? 0 : -1;
    ranks.set(drainId, Math.max(ranks.get(drainId), lastItemRank + 1));
  }

  const rankValues = [...new Set([...uniqueNodes.keys()].map((id) => ranks.get(id)))].sort((a, b) => a - b);
  const rankWidths = new Map(rankValues.map((rank) => [rank, 0]));
  for (const [id, node] of uniqueNodes) {
    const rank = ranks.get(id);
    rankWidths.set(rank, Math.max(rankWidths.get(rank), nodeWidth(node)));
  }
  const columnX = new Map();
  let cursor = PADDING;
  for (const rank of rankValues) {
    columnX.set(rank, cursor);
    cursor += rankWidths.get(rank) + COLUMN_GAP;
  }

  const positions = new Map();
  const itemHeights = new Map(
    itemNodes.map((node) => [node.id, cardContent(node, actionsFor(node)).height])
  );
  const rankMembers = new Map(rankValues.map((rank) => [rank, []]));
  for (const node of itemNodes) rankMembers.get(ranks.get(node.id)).push(node);
  for (const members of rankMembers.values()) members.sort(itemSortKey);

  const desired = new Map();
  const stackRank = (members) => {
    let y = PADDING;
    for (const node of members) {
      const height = itemHeights.get(node.id);
      positions.set(node.id, { x: columnX.get(ranks.get(node.id)), y, width: CARD_WIDTH, height, kind: "item" });
      desired.set(node.id, y + height / 2);
      y += height + ROW_GAP;
    }
    return y - ROW_GAP;
  };
  let itemBottom = PADDING;
  for (const rank of rankValues) itemBottom = Math.max(itemBottom, stackRank(rankMembers.get(rank)));

  // Barycentre sweeps over blocker edges keep each card near its parents; flow
  // edges to the source/drain nodes are decorative and must not drag the ranks.
  const blockers = new Map(itemNodes.map((node) => [node.id, []]));
  for (const edge of edges) {
    if (edge.kind !== "blocker") continue;
    blockers.get(edge.blocked_id)?.push(edge.blocker_id);
  }
  const placeRank = (rank, neighbours) => {
    const members = rankMembers.get(rank);
    if (!members.length) return;
    const centreOf = (id) => {
      const position = positions.get(id);
      return position ? position.y + position.height / 2 : null;
    };
    const entries = members.map((node) => {
      const centres = (neighbours.get(node.id) || []).map(centreOf).filter((value) => value !== null);
      return {
        node,
        height: itemHeights.get(node.id),
        ideal: centres.length ? centres.reduce((sum, value) => sum + value, 0) / centres.length : null,
      };
    });
    entries.sort((a, b) => {
      const ay = a.ideal ?? desired.get(a.node.id) ?? PADDING;
      const by = b.ideal ?? desired.get(b.node.id) ?? PADDING;
      return ay - by || itemSortKey(a.node, b.node);
    });
    let previousBottom = PADDING - ROW_GAP;
    for (const entry of entries) {
      const top = entry.ideal === null ? previousBottom + ROW_GAP : entry.ideal - entry.height / 2;
      const y = Math.max(PADDING, top, previousBottom + ROW_GAP);
      positions.set(entry.node.id, {
        x: columnX.get(rank),
        y,
        width: CARD_WIDTH,
        height: entry.height,
        kind: "item",
      });
      desired.set(entry.node.id, y + entry.height / 2);
      previousBottom = y + entry.height;
    }
    itemBottom = Math.max(itemBottom, previousBottom);
  };
  // One forward pass: the first item rank is the seed; each deeper rank drops
  // down to the cards that actually block it, with push-down for clearance.
  for (const rank of rankValues) placeRank(rank, blockers);

  const targetCentres = new Map(sourceIds.map((id) => [id, []]));
  for (const edge of edges) {
    const target = positions.get(edge.blocked_id);
    if (target && targetCentres.has(edge.blocker_id)) targetCentres.get(edge.blocker_id).push(target.y + target.height / 2);
  }
  const sourceRows = sourceNodes
    .map((node) => {
      const centres = targetCentres.get(node.id);
      const centre = centres.length
        ? centres.reduce((sum, value) => sum + value, 0) / centres.length
        : PADDING + SOURCE_HEIGHT / 2;
      return { node, y: centre - SOURCE_HEIGHT / 2 };
    })
    .sort((a, b) => a.y - b.y || stableCompare(a.node.id, b.node.id));
  for (let index = 1; index < sourceRows.length; index += 1) {
    sourceRows[index].y = Math.max(sourceRows[index].y, sourceRows[index - 1].y + SOURCE_SPACING);
  }
  if (itemNodes.length && sourceRows.length) {
    const overflow = sourceRows[sourceRows.length - 1].y + SOURCE_HEIGHT - itemBottom;
    if (overflow > 0) for (const row of sourceRows) row.y = Math.max(PADDING, row.y - overflow);
  }
  for (const row of sourceRows) {
    positions.set(row.node.id, {
      x: columnX.get(ranks.get(row.node.id)),
      y: row.y,
      width: SOURCE_WIDTH,
      height: SOURCE_HEIGHT,
      kind: "source",
    });
  }

  if (drainNode) {
    const incoming = edges
      .filter((edge) => edge.blocked_id === drainId)
      .map((edge) => positions.get(edge.blocker_id))
      .filter(Boolean);
    let y = PADDING;
    if (incoming.length) {
      const centre = incoming.reduce((sum, position) => sum + position.y + position.height / 2, 0) / incoming.length;
      y = clamp(centre - DRAIN_HEIGHT / 2, PADDING, itemBottom - DRAIN_HEIGHT);
    } else if (itemBottom > PADDING) {
      y = clamp(itemBottom / 2 - DRAIN_HEIGHT / 2, PADDING, itemBottom - DRAIN_HEIGHT);
    }
    positions.set(drainId, {
      x: columnX.get(ranks.get(drainId)),
      y,
      width: DRAIN_WIDTH,
      height: DRAIN_HEIGHT,
      kind: "drain",
    });
  }

  let width = PADDING * 2;
  let height = PADDING * 2;
  for (const position of positions.values()) {
    width = Math.max(width, position.x + position.width + PADDING);
    height = Math.max(height, position.y + position.height + PADDING);
  }
  return { positions, edges, issues, width, height, sourceIds, drainId, cyclicNodeIds };
}

function svgElement(name, attrs = {}) {
  const element = document.createElementNS(SVG_NS, name);
  for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, String(value));
  return element;
}

function arrowDefs(svg) {
  const id = `graph-arrow-${++renderSequence}`;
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
  const baseClass = `graph-node${options.cyclic ? " graph-node-cycle" : ""}`;
  const group = svgElement("g", {
    class: baseClass,
    role: "button",
    tabindex: "0",
    "data-item-id": id,
    "aria-label": `${card.title || node.title || id}. ${card.status_indicator || `${node.stage}, ${node.status}`}. ${(Array.isArray(card.fields) ? card.fields : []).map((row) => (row && typeof row === "object" ? `${row.label} ${row.value}` : "")).filter(Boolean).join(". ")}${estimateText(card) ? `. Estimates ${estimateText(card)}` : ""}.`,
  });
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

export function renderWorkGraph(container, graphData, options = {}) {
  const onSelectItem = typeof options.onSelectItem === "function" ? options.onSelectItem : () => {};
  const onAction = typeof options.onAction === "function" ? options.onAction : () => {};
  const scrollLeft = container.scrollLeft;
  const scrollTop = container.scrollTop;
  const focusedId = document.activeElement?.getAttribute?.("data-item-id") || "";
  container.innerHTML = "";

  const layout = layoutWorkGraph(graphData);
  if (!layout.positions.size) {
    container.textContent = "No work items yet.";
    return;
  }

  const nodes = new Map();
  for (const raw of Array.isArray(graphData?.nodes) ? graphData.nodes : []) {
    const id = itemId(raw);
    if (!id || nodes.has(id)) continue;
    nodes.set(id, { ...raw, id, kind: nodeKind(raw) });
  }

  if (layout.issues.length) {
    const notice = document.createElement("p");
    notice.className = "graph-warning";
    notice.setAttribute("role", "status");
    notice.textContent = layout.issues.join(" ");
    container.appendChild(notice);
  }

  const svg = svgElement("svg", {
    width: layout.width,
    height: layout.height,
    role: "group",
    "aria-label": "Source to Shipped work graph",
  });
  container.appendChild(svg);
  const markerId = arrowDefs(svg);

  const edgeElements = [];
  for (const edge of layout.edges) {
    const from = layout.positions.get(edge.blocker_id);
    const to = layout.positions.get(edge.blocked_id);
    if (!from || !to) continue;
    const sourceX = from.x + from.width;
    const sourceY = from.y + from.height / 2;
    const targetX = to.x;
    const targetY = to.y + to.height / 2;
    let pathData;
    if (from.x === to.x) {
      const outsideX = Math.max(sourceX, targetX) + 46;
      pathData = `M ${sourceX} ${sourceY} C ${outsideX} ${sourceY}, ${outsideX} ${targetY}, ${targetX} ${targetY}`;
    } else {
      const gapMid = (sourceX + targetX) / 2;
      pathData = `M ${sourceX} ${sourceY} C ${gapMid} ${sourceY}, ${gapMid} ${targetY}, ${targetX} ${targetY}`;
    }
    const classes = ["graph-edge"];
    if (edge.kind === "flow") classes.push("graph-edge-flow");
    if (layout.cyclicNodeIds.has(edge.blocker_id) && layout.cyclicNodeIds.has(edge.blocked_id)) classes.push("graph-edge-cycle");
    const baseClass = classes.join(" ");
    const path = svgElement("path", {
      d: pathData,
      class: baseClass,
      "data-blocker-id": edge.blocker_id,
      "data-blocked-id": edge.blocked_id,
      "marker-end": `url(#${markerId})`,
    });
    svg.appendChild(path);
    edgeElements.push({ element: path, baseClass, from: edge.blocker_id, to: edge.blocked_id });
  }

  const nodeElements = [];
  for (const [id, position] of layout.positions) {
    const node = nodes.get(id);
    if (!node) continue;
    if (position.kind === "source") {
      appendSource(svg, node, position);
    } else if (position.kind === "drain") {
      appendDrain(svg, node, position);
    } else {
      const cyclic = layout.cyclicNodeIds.has(id);
      const element = appendCard(svg, node, position, { cyclic, onSelectItem, onAction });
      nodeElements.push({ element, id, baseClass: `graph-node${cyclic ? " graph-node-cycle" : ""}` });
    }
  }

  if (![...nodes.values()].some((node) => node.kind === "item")) {
    const note = document.createElement("p");
    note.className = "meta";
    note.textContent = "No work items yet.";
    container.appendChild(note);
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

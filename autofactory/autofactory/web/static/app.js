import { renderDagrBoard } from "/board-dagr.js";
import { renderWorkGraph } from "/graph.js";

const renderGraph = new URLSearchParams(location.search).get("graph") === "classic" ? renderWorkGraph : renderDagrBoard;
let schedulerPaused = false;
let lastGraphSnapshot = "";
let lastLaneSnapshot = "";

async function api(method, path, body = null) {
  const opts = { method, headers: { Accept: "application/json" } };
  if (body !== null) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(path, opts);
  const data = await res.json();
  if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
  return data;
}

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}

async function openItemDrawer(itemId) {
  const data = await api("GET", `/api/items/${encodeURIComponent(itemId)}`);
  document.getElementById("drawer-title").textContent = `${data.item.title} (${itemId})`;
  document.getElementById("drawer-body").textContent = JSON.stringify(data, null, 2);
  document.getElementById("item-drawer").classList.remove("hidden");
}

async function runItemAction(itemId, action) {
  if (action === "inspect") {
    await openItemDrawer(itemId);
    return;
  }
  await api("POST", `/api/items/${encodeURIComponent(itemId)}/${action}`, { reason: `web-ui:${action}` });
  await refreshAll();
}

async function refreshAll() {
  const [status, gatesRes, fleetRes, graphRes, receiptsRes, prsRes, lanesRes, discoveryRes, shippedRes] = await Promise.all([
    api("GET", "/api/status"),
    api("GET", "/api/gates?status=pending"),
    api("GET", "/api/fleet"),
    api("GET", "/api/graph"),
    api("GET", "/api/receipts"),
    api("GET", "/api/prs"),
    api("GET", "/api/lanes"),
    api("GET", "/api/items?stage=discovery"),
    api("GET", "/api/shipped"),
  ]);

  schedulerPaused = !!status.scheduler_paused;
  document.getElementById("sched-badge").textContent = schedulerPaused ? "Scheduler: paused" : "Scheduler: active";
  document.getElementById("btn-sched-toggle").textContent = schedulerPaused ? "Resume Scheduler" : "Pause Scheduler";
  document.getElementById("gate-count").textContent = String((gatesRes.gates || []).length);

  renderGates(gatesRes.gates || []);
  renderDiscovery(discoveryRes.items || []);
  renderFleet(fleetRes);
  const graphSnapshot = JSON.stringify(graphRes);
  if (graphSnapshot !== lastGraphSnapshot) {
    renderGraph(document.getElementById("graph-container"), graphRes, {
      onSelectItem: openItemDrawer,
      onAction: runItemAction,
    });
    lastGraphSnapshot = graphSnapshot;
  }
  renderReceipts(receiptsRes.receipts || []);
  renderPRs(prsRes.prs || []);
  renderLanes(lanesRes.lanes || []);
  renderShipped(shippedRes.items || []);
}

function shippedTime(item) {
  const parsed = Date.parse(item.shipped_at || "");
  return Number.isFinite(parsed) ? parsed : 0;
}

function formatShippedAt(value) {
  const parsed = Date.parse(value || "");
  if (!Number.isFinite(parsed)) return String(value || "unknown");
  const date = new Date(parsed);
  const pad = (number) => String(number).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function renderShipped(items) {
  const root = document.getElementById("shipped-board");
  root.innerHTML = "";
  const ordered = [...items].sort((a, b) => shippedTime(b) - shippedTime(a));
  if (!ordered.length) {
    root.appendChild(el("div", "meta", "Nothing shipped in the last 7 days."));
    return;
  }
  for (const item of ordered) {
    const card = el("div", "card");
    card.appendChild(el("strong", "", item.title || item.id));
    card.appendChild(el("div", "meta", `shipped ${formatShippedAt(item.shipped_at)}`));
    card.appendChild(
      el("div", "meta", `origin: ${item.track} · ${item.target_lane || "no lane"} · source ${item.source || "unknown"}`)
    );
    const row = el("div", "row-actions");
    if (item.pr_url) {
      const link = el("a", "btn-link", "PR");
      link.href = item.pr_url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      row.appendChild(link);
    }
    const inspect = el("button", "", "Inspect");
    inspect.onclick = () => openItemDrawer(item.id);
    row.appendChild(inspect);
    card.appendChild(row);
    root.appendChild(card);
  }
}

function renderLanes(names) {
  const snapshot = names.join(",");
  if (snapshot === lastLaneSnapshot) return; // keep an open dropdown open across SSE refreshes
  lastLaneSnapshot = snapshot;
  const select = document.getElementById("lane-select");
  const previous = select.value;
  select.innerHTML = "";
  select.appendChild(el("option", "", "lane…")).value = "";
  for (const name of names) {
    select.appendChild(el("option", "", name)).value = name;
  }
  select.value = names.includes(previous) ? previous : "";
}

function sourceUrl(item) {
  const spec = item.spec || {};
  const recorded = Array.isArray(spec.source_urls) ? spec.source_urls : [];
  const fallback = item.model_repo ? `https://huggingface.co/${item.model_repo}` : "";
  for (const raw of [...recorded, fallback]) {
    try {
      const url = new URL(String(raw));
      if (url.protocol === "https:" || url.protocol === "http:") return url.href;
    } catch {
      // ignore unparsable source entries
    }
  }
  return "";
}

function renderDiscovery(items) {
  const root = document.getElementById("discovery-cards");
  const candidates = items.filter((i) => i.stage === "discovery");
  document.getElementById("discovery-count").textContent = String(candidates.length);
  root.innerHTML = "";
  if (!candidates.length) {
    root.appendChild(el("div", "meta", "No discovered candidates waiting for a decision."));
    return;
  }
  for (const it of candidates) {
    const spec = it.spec || {};
    const card = el("div", "card");
    card.appendChild(el("strong", "", it.title));
    const facts = [
      it.id,
      it.kind,
      it.model_repo,
      spec.quantization,
      spec.license ? `license ${spec.license}` : "",
    ].filter(Boolean);
    card.appendChild(el("div", "meta", facts.join(" · ")));
    if (spec.rationale) card.appendChild(el("div", "meta", spec.rationale));

    const row = el("div", "row-actions");
    const href = sourceUrl(it);
    if (href) {
      const more = el("a", "btn-link", "more info");
      more.href = href;
      more.target = "_blank";
      more.rel = "noopener noreferrer";
      row.appendChild(more);
    } else {
      const more = el("button", "", "more info");
      more.disabled = true;
      more.title = "no source URL recorded";
      row.appendChild(more);
    }

    const accept = el("button", "", "accept");
    accept.onclick = async () => {
      await api("POST", `/api/items/${encodeURIComponent(it.id)}/promote`, {
        reason: "web-ui: discovery accept",
      });
      await refreshAll();
    };
    row.appendChild(accept);

    const reject = el("button", "", "reject");
    reject.onclick = async () => {
      await api("POST", `/api/items/${encodeURIComponent(it.id)}/cancel`, {
        reason: "web-ui: discovery reject",
      });
      await refreshAll();
    };
    row.appendChild(reject);

    card.appendChild(row);
    root.appendChild(card);
  }
}

function renderGates(gates) {
  const root = document.getElementById("gates-list");
  root.innerHTML = "";
  if (!gates.length) {
    root.appendChild(el("div", "meta", "No pending approval gates."));
    return;
  }
  for (const g of gates) {
    const card = el("div", "card");
    card.appendChild(el("strong", "", `[${g.gate_type}] ${g.summary}`));
    card.appendChild(el("div", "meta", `Gate ${g.id} · Item ${g.item_id} · Requested ${g.requested_at}`));
    if (g.details && typeof g.details === "object" && Object.keys(g.details).length) {
      const det = el("details");
      det.appendChild(el("summary", "", "details"));
      det.appendChild(el("pre", "", JSON.stringify(g.details, null, 2)));
      card.appendChild(det);
    }
    const note = el("input");
    note.placeholder = "Decision note (optional)";
    card.appendChild(note);
    const row = el("div", "row-actions");
    for (const act of ["approve", "reject", "defer"]) {
      const b = el("button", "", act);
      b.onclick = async () => {
        await api("POST", `/api/gates/${encodeURIComponent(g.id)}/${act}`, { actor: "operator", note: note.value });
        await refreshAll();
      };
      row.appendChild(b);
    }
    card.appendChild(row);
    root.appendChild(card);
  }
}

function renderFleet(fleet) {
  const nRoot = document.getElementById("fleet-nodes");
  nRoot.innerHTML = "";
  for (const n of fleet.nodes || []) {
    const card = el("div", "card");
    card.appendChild(el("strong", "", `${n.node_id} (${n.role})`));
    card.appendChild(
      el("div", "meta", `health=${n.health} · mem=${n.mem_avail_pct ?? "?"}% · beegfs=${n.beegfs_ok ?? "?"}`)
    );
    card.appendChild(
      el("div", "meta", `containers: ${(n.running_containers || []).join(", ") || "none"}`)
    );
    nRoot.appendChild(card);
  }

  const lRoot = document.getElementById("leases-list");
  lRoot.innerHTML = "";
  for (const le of fleet.leases || []) {
    const card = el("div", "card");
    card.appendChild(
      el("strong", "", `${le.permanent ? "FENCE" : "LEASE"} ${le.id} · ${(le.node_ids || []).join(", ")}`)
    );
    card.appendChild(el("div", "meta", `holder=${le.holder} · purpose=${le.purpose} · workload=${le.workload || "-"} · ${le.reason}`));
    const btn = el("button", "", le.permanent ? "Unfence (force)" : "Release");
    btn.onclick = async () => {
      if (le.permanent) {
        await api("DELETE", "/api/fences", { lease_id: le.id, reason: "web-ui unfence", force: true });
      } else {
        await api("DELETE", `/api/leases/${encodeURIComponent(le.id)}`, { reason: "web-ui release" });
      }
      await refreshAll();
    };
    card.appendChild(btn);
    lRoot.appendChild(card);
  }
}

function renderReceipts(receipts) {
  const root = document.getElementById("receipts-list");
  root.innerHTML = "";
  for (const r of receipts) {
    const card = el("div", "card");
    card.appendChild(el("strong", "", `${r.id} · ${r.recipe_path}`));
    card.appendChild(
      el("div", "meta", `item=${r.item_id} · boot=${r.boot_verdict} · oom=${r.oom_verdict} · measured=${r.measured}`)
    );
    root.appendChild(card);
  }
}

function renderPRs(prs) {
  const root = document.getElementById("prs-list");
  root.innerHTML = "";
  for (const p of prs) {
    const card = el("div", "card");
    card.appendChild(el("strong", "", `${p.title} (${p.stage}/${p.status})`));
    card.appendChild(el("div", "meta", `branch=${p.pr_branch} · url=${p.pr_url || "pending"}`));
    root.appendChild(card);
  }
}

// Tabs
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".panel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById(`tab-${btn.dataset.tab}`).classList.add("active");
  });
});

document.getElementById("drawer-close").onclick = () => document.getElementById("item-drawer").classList.add("hidden");
const DISCOVERY_LOG_LINES = 300;
const pageLoadMs = Date.now();

function logDiscovery(line) {
  const log = document.getElementById("discovery-log");
  log.appendChild(document.createTextNode(`${line}\n`));
  while (log.childNodes.length > DISCOVERY_LOG_LINES) log.removeChild(log.firstChild);
  log.scrollTop = log.scrollHeight;
}

async function runDiscovery(focusHint = "") {
  const body = focusHint ? { focus_hint: focusHint } : {};
  const result = await api("POST", "/api/discovery/run", body);
  const log = document.getElementById("discovery-log");
  log.textContent = "";
  logDiscovery(`queued discovery run ${result?.result?.run_id ?? "(no run id)"}`);
}

document.getElementById("btn-discover").onclick = () => {
  document.querySelector('[data-tab="discovery"]').click();
  return runDiscovery();
};
document.getElementById("discovery-form").onsubmit = async (e) => {
  e.preventDefault();
  const hint = String(new FormData(e.target).get("focus_hint") || "").trim();
  await runDiscovery(hint);
  e.target.reset();
};
document.getElementById("btn-probe").onclick = async () => {
  await api("POST", "/api/fleet/probe", {});
  await refreshAll();
};
document.getElementById("btn-sched-toggle").onclick = async () => {
  await api("POST", schedulerPaused ? "/api/scheduler/resume" : "/api/scheduler/pause", {});
  await refreshAll();
};

document.getElementById("enqueue-form").onsubmit = async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  await api("POST", "/api/items", {
    title: fd.get("title"),
    model_repo: fd.get("model_repo"),
    track: fd.get("track"),
    source: fd.get("source"),
    target_lane: fd.get("target_lane") || "",
    node_cost: Number(fd.get("node_cost")),
    priority_tier: Number(fd.get("priority_tier")),
  });
  e.target.reset();
  await refreshAll();
};

document.getElementById("lane-form").onsubmit = async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const lane = String(fd.get("lane_name")).trim();
  await api("POST", "/api/lanes", { name: lane });
  e.target.reset();
  await refreshAll();
  document.getElementById("lane-select").value = lane;
};

document.getElementById("reserve-form").onsubmit = async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  await api("POST", "/api/leases", {
    node_ids: String(fd.get("node_ids")).split(",").map((s) => s.trim()).filter(Boolean),
    holder: fd.get("holder"),
    ttl_s: Number(fd.get("ttl_s")),
    reason: fd.get("reason"),
  });
  await refreshAll();
};

document.getElementById("fence-form").onsubmit = async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  await api("POST", "/api/fences", {
    node_ids: String(fd.get("node_ids")).split(",").map((s) => s.trim()).filter(Boolean),
    workload: fd.get("workload"),
    reason: fd.get("reason"),
  });
  await refreshAll();
};

document.getElementById("dep-form").onsubmit = async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  await api("POST", "/api/dependencies", {
    blocker_id: fd.get("blocker_id"),
    blocked_id: fd.get("blocked_id"),
  });
  e.target.reset();
  await refreshAll();
};

// Live SSE updates
const sse = new EventSource("/api/events");
sse.onopen = () => {
  document.getElementById("sse-badge").textContent = "SSE: live";
};
sse.onerror = () => {
  document.getElementById("sse-badge").textContent = "SSE: reconnecting";
};
sse.onmessage = (e) => {
  let ev;
  try {
    ev = JSON.parse(e.data);
  } catch {
    return;
  }
  if (ev.entity_type === "discovery" && Date.parse(ev.ts) >= pageLoadMs) {
    const payload = ev.payload || {};
    if (ev.event_type === "discovery.progress") logDiscovery(payload.line);
    else if (ev.event_type === "discovery.queued") logDiscovery(`queued (focus: ${payload.focus_hint})`);
    else if (ev.event_type === "discovery.started") logDiscovery("sweep started");
    else if (ev.event_type === "discovery.finished")
      logDiscovery(
        `finished: ok=${payload.ok}, discovered=${(payload.discovered || []).length}, skipped=${(payload.skipped_duplicates || []).length}, cost=${payload.cost_usd}`
      );
    else if (ev.event_type === "discovery.failed") logDiscovery(`failed: ${payload.error}`);
    if (ev.event_type === "discovery.finished" || ev.event_type === "discovery.failed") refreshAll();
    return;
  }
  refreshAll();
};

refreshAll();

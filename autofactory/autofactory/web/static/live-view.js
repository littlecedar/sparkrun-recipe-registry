// Zero-build live view: global SSE, drawer with run history + tail, activity feed.
// Pure helpers are exported for the node-gated tests.

const MAX_FEED_ROWS = 200;
const MAX_TAIL_LINES = 2000;

export function summarizeEvent(event) {
  const payload = event && event.payload && typeof event.payload === "object" ? event.payload : {};
  const type = String((event && event.event_type) || "");
  if (type === "stage_run.progress" || type === "troubleshooting.progress" || type === "discovery.progress") {
    return String(payload.line || "");
  }
  if (type === "stage_run.started") {
    return `${payload.stage || ""} attempt ${payload.attempt || "?"} (${payload.runner_kind || "?"})`;
  }
  if (type === "stage_run.finished") {
    return `${payload.status || ""}${payload.error_class ? ` · ${payload.error_class}` : ""}${payload.cost_usd ? ` · $${Number(payload.cost_usd).toFixed(3)}` : ""}`;
  }
  if (type === "item.transitioned") {
    return `${payload.from_stage || "?"}/${payload.from_status || "?"} → ${payload.to_stage || "?"}/${payload.to_status || "?"}${payload.reason ? ` · ${payload.reason}` : ""}`;
  }
  if (type === "troubleshooting.started") return "troubleshooting started";
  if (type === "troubleshooting.action") {
    return `${payload.action || ""}${payload.reason ? ` · ${payload.reason}` : ""}`;
  }
  if (type === "gate.opened") return `gate ${payload.gate_type || ""} ${payload.summary || ""}`;
  if (type === "gate.resolved") return `gate ${payload.gate_type || ""} ${payload.status || ""}`;
  if (type === "lease.acquired") return `lease ${(payload.node_ids || []).join(",")} · ${payload.holder || ""}`;
  if (type === "event.pruned") return `pruned ${payload.progress_deleted || 0} progress / ${payload.evidence_deleted || 0} evidence`;
  const keys = Object.keys(payload);
  if (!keys.length) return "";
  return describePayload(payload);
}

function labelKey(key) {
  const text = String(key || "").replace(/_/g, " ").trim();
  return text ? text[0].toUpperCase() + text.slice(1) : "Value";
}

function scalarText(value) {
  if (value === null || value === undefined) return "";
  if (typeof value === "object") {
    if (Array.isArray(value)) return `${value.length} entries`;
    return Object.keys(value).map(labelKey).join(", ");
  }
  return String(value);
}

export function describePayload(payload) {
  if (payload === null || payload === undefined) return "";
  if (typeof payload !== "object") return String(payload).slice(0, 160);
  const keys = Object.keys(payload);
  if (!keys.length) return "";
  return keys
    .map((key) => {
      const text = scalarText(payload[key]);
      return text ? `${labelKey(key)}: ${text}` : "";
    })
    .filter(Boolean)
    .join(" · ")
    .slice(0, 160);
}

export function entityTarget(event) {
  if (!event) return null;
  if (event.entity_type === "item") return { kind: "item", id: String(event.entity_id || "") };
  if (event.entity_type === "stage_run") {
    const payload = event.payload && typeof event.payload === "object" ? event.payload : {};
    const item = String(payload.item_id || "");
    return item ? { kind: "item", id: item, runId: String(event.entity_id || "") } : null;
  }
  return null;
}

export function pickCurrentRun(item, runs) {
  const list = Array.isArray(runs) ? runs : [];
  if (!list.length) return null;
  const last = list[list.length - 1];
  if (item && item.status === "running") {
    for (let index = list.length - 1; index >= 0; index -= 1) {
      const run = list[index];
      if (run.status === "running" && run.stage === item.stage) return run;
    }
  }
  // A queued/terminal item has no live run: prefer the newest finished run
  // that carries a log, so a stale restart leftover is not shown as current.
  for (let index = list.length - 1; index >= 0; index -= 1) {
    const run = list[index];
    if (run.finished_at && run.log_path) return run;
  }
  return last;
}

export function boundedRows(rows, max = MAX_FEED_ROWS) {
  const list = Array.isArray(rows) ? rows : [];
  return list.length > max ? list.slice(list.length - max) : list;
}

export function filterEvent(event, filters) {
  const f = filters || {};
  if (f.entityType && event.entity_type !== f.entityType) return false;
  if (f.eventType && !String(event.event_type || "").includes(f.eventType)) return false;
  if (f.search) {
    const needle = String(f.search).toLowerCase();
    const hay = `${event.event_type || ""} ${event.entity_id || ""} ${JSON.stringify(event.payload || {})}`.toLowerCase();
    if (!hay.includes(needle)) return false;
  }
  return true;
}

export function tailFormat(run) {
  return run && run.runner_kind === "omp" ? "progress" : "raw";
}

function csrf() {
  const meta = document.querySelector('meta[name="csrf-token"]');
  return meta ? meta.content : "";
}

function fmtTs(raw) {
  const date = new Date(raw);
  if (Number.isNaN(date.getTime())) return String(raw || "");
  return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function humanLabel(value) {
  const words = {
    pre_production: "pre-production",
    fit_assessment: "fit check",
    performance_assessment: "performance test",
    inclusion_assessment: "inclusion review",
    asset_acquisition: "asset acquisition",
    awaiting_approval: "waiting for approval",
    support: "technical support",
  };
  const text = String(value || "");
  return words[text] || text.replaceAll("_", " ");
}

// ---------------------------------------------------------------- live input guard
// A swap replaces a whole [data-live] node, so anything typed into one is lost. The
// baseline is the value each control had when it entered the page.
const INPUT_SELECTOR = "input, textarea, select, [contenteditable]";
const PASSIVE_INPUT_TYPES = new Set(["hidden", "submit", "button", "reset"]);
const inputBaselines = new WeakMap();

function controlValue(el) {
  if (el.hasAttribute && el.hasAttribute("contenteditable")) return el.textContent ?? "";
  if (el.type === "checkbox" || el.type === "radio") return el.checked;
  if (el.selectedOptions) {
    return Array.from(el.selectedOptions, (option) => option.value).join("\u0000");
  }
  return el.value ?? "";
}

export function captureInputBaseline(root) {
  for (const el of root.querySelectorAll(INPUT_SELECTOR)) inputBaselines.set(el, controlValue(el));
}

export function hasUnsavedInput(root) {
  for (const el of root.querySelectorAll(INPUT_SELECTOR)) {
    if (PASSIVE_INPUT_TYPES.has(String(el.type || "").toLowerCase())) continue;
    const value = controlValue(el);
    if (!inputBaselines.has(el)) inputBaselines.set(el, value);
    else if (inputBaselines.get(el) !== value) return true;
  }
  return false;
}

function domPath(el, root) {
  const path = [];
  let node = el;
  while (node && node !== root) {
    const parent = node.parentNode;
    if (!parent) return null;
    path.unshift(Array.prototype.indexOf.call(parent.children, node));
    node = parent;
  }
  return node === root ? path : null;
}

function captureFocus(el, root) {
  const path = domPath(el, root);
  if (!path) return null;
  let start = null;
  let end = null;
  try {
    start = el.selectionStart;
    end = el.selectionEnd;
  } catch {
    /* input types without a selection (number, file) throw on the getter */
  }
  return { path, tag: el.tagName, start, end };
}

function restoreFocus(root, saved) {
  let target = root;
  for (const index of saved.path) {
    target = target.children && target.children[index];
    if (!target) return;
  }
  if (saved.tag && target.tagName !== saved.tag) return;
  if (typeof target.focus !== "function") return;
  target.focus();
  if (typeof saved.start === "number" && typeof target.setSelectionRange === "function") {
    const max = String(target.value ?? "").length;
    target.setSelectionRange(Math.min(saved.start, max), Math.min(saved.end ?? saved.start, max));
  }
}

function captureScrolls(root) {
  const state = [];
  for (const el of [root, ...root.querySelectorAll("*")]) {
    if (!el.scrollTop && !el.scrollLeft) continue;
    const path = domPath(el, root);
    if (path) state.push([path, el.scrollTop, el.scrollLeft]);
  }
  return state;
}

function restoreScrolls(root, state) {
  for (const [path, top, left] of state) {
    let target = root;
    for (const index of path) {
      target = target.children && target.children[index];
      if (!target) break;
    }
    if (!target) continue;
    target.scrollTop = top;
    target.scrollLeft = left;
  }
}

function setLivePaused(paused) {
  const note = document.getElementById("live-paused-note");
  if (note) note.hidden = !paused;
}

export function installLiveInputGuard() {
  captureInputBaseline(document);
  document.addEventListener(
    "submit",
    (event) => {
      // A normal post reloads the page; a fetch-based submit does not, and either way
      // the values just sent are no longer unsaved input.
      const form = event.target;
      if (form && form.querySelectorAll) captureInputBaseline(form);
      setLivePaused(hasUnsavedInput(document));
    },
    true,
  );
}

export function refreshLive() {
  if (hasUnsavedInput(document)) {
    setLivePaused(true);
    return;
  }
  const target = location.pathname + location.search;
  fetch("/board/live/?url=" + encodeURIComponent(target), {
    headers: { Accept: "application/json" },
  })
    .then((response) => (response.ok ? response.json() : Promise.reject(new Error("http"))))
    .then((payload) => {
      // The operator can type while the fetch is in flight; check again before destroying it.
      if (hasUnsavedInput(document)) {
        setLivePaused(true);
        return;
      }
      setLivePaused(false);
      const fragments = (payload && payload.fragments) || {};
      const active = document.activeElement;
      const activeLive = active && active.closest ? active.closest("[data-live]") : null;
      const focus = activeLive ? captureFocus(active, activeLive) : null;
      const scrollX = window.scrollX;
      const scrollY = window.scrollY;
      const parsed = new DOMParser().parseFromString(
        Object.values(fragments).join(""),
        "text/html",
      );
      let focusRoot = null;
      for (const current of document.querySelectorAll("[data-live]")) {
        if (!Object.prototype.hasOwnProperty.call(fragments, current.id)) continue;
        const next = parsed.getElementById(current.id);
        if (!next) continue;
        if (current === activeLive) focusRoot = next;
        const scrolls = captureScrolls(current);
        current.replaceWith(next);
        restoreScrolls(next, scrolls);
      }
      captureInputBaseline(document);
      if (focus && focusRoot) restoreFocus(focusRoot, focus);
      if (window.scrollTo) window.scrollTo(scrollX, scrollY);
    })
    .catch(() => {});
}

// ---------------------------------------------------------------- drawer
export function installDrawer() {
  const drawer = document.getElementById("item-drawer");
  if (!drawer) return;
  const title = document.getElementById("drawer-title");
  const body = document.getElementById("drawer-body");
  const closeButton = document.getElementById("drawer-close");
  const sseBadge = document.getElementById("sse-badge");
  let returnFocus = null;
  const state = {
    itemId: "",
    item: null,
    selectedRunId: "",
    timer: 0,
    ws: null,
    paused: false,
    follow: true,
    pending: [],
    text: "",
    offset: 0,
    first: true,
    lastSeq: 0,
    closed: true,
    generation: 0,
  };

  const openDrawer = (heading, node) => {
    returnFocus = document.activeElement;
    title.textContent = heading;
    body.replaceChildren(node);
    drawer.classList.remove("hidden");
    closeButton.focus();
  };
  window.factoryOpenDrawer = (heading, text) => {
    const pre = document.createElement("pre");
    pre.textContent = String(text || "");
    openDrawer(heading, pre);
  };

  // A refused transition: name the gate and its holder, and offer the honest handles.
  window.factoryShowBlock = (block) => {
    const data = block && typeof block === "object" ? block : {};
    const wrapper = document.createElement("div");
    const message = document.createElement("p");
    message.className = "card-purpose";
    message.textContent =
      data.message || "This item can't move yet; the board refused the action.";
    wrapper.appendChild(message);
    const gateLine = document.createElement("p");
    gateLine.className = "meta";
    gateLine.textContent = [
      data.gate_id,
      data.kind,
      data.state,
      data.age ? `open ${data.age}` : "",
    ]
      .filter(Boolean)
      .join(" · ");
    wrapper.appendChild(gateLine);
    const holder = data.holder && typeof data.holder === "object" ? data.holder : null;
    if (holder) {
      const rows = [
        ["Handled by", `delegated support ${holder.support_item_id || ""} — ${holder.title || ""}`],
        ["Support tier", holder.tier || ""],
        ["Support age", holder.age || ""],
        ["Support state", holder.state || ""],
      ].filter((row) => row[1]);
      if (rows.length) {
        const table = document.createElement("table");
        table.className = "card-fields";
        const body = document.createElement("tbody");
        for (const [label, value] of rows) {
          const tr = document.createElement("tr");
          const th = document.createElement("th");
          th.scope = "row";
          th.textContent = label;
          const td = document.createElement("td");
          td.textContent = String(value);
          tr.append(th, td);
          body.appendChild(tr);
        }
        table.appendChild(body);
        wrapper.appendChild(table);
      }
    }
    const actions = document.createElement("div");
    actions.className = "row-actions";
    const wait = document.createElement("button");
    wait.type = "button";
    wait.textContent = "Keep waiting";
    wait.addEventListener("click", () => closeDrawer());
    const open = document.createElement("a");
    open.className = "btn-link";
    open.href = data.href || "#";
    open.textContent = "Open the card";
    actions.append(wait, open);
    wrapper.appendChild(actions);
    const cancel = data.cancel && typeof data.cancel === "object" ? data.cancel : null;
    if (cancel && cancel.endpoint) {
      const form = document.createElement("form");
      form.method = "post";
      form.action = cancel.endpoint;
      const token = document.createElement("input");
      token.type = "hidden";
      token.name = "csrfmiddlewaretoken";
      token.value = csrf();
      const next = document.createElement("input");
      next.type = "hidden";
      next.name = "next";
      next.value = location.pathname;
      const label = document.createElement("label");
      label.textContent = cancel.reason_label || "Why cancel this gate?";
      const reason = document.createElement("textarea");
      reason.name = "reason";
      reason.rows = 2;
      reason.maxLength = 500;
      reason.required = true;
      label.appendChild(reason);
      const effect = document.createElement("p");
      effect.className = "meta";
      effect.textContent = cancel.effect || "";
      const submit = document.createElement("button");
      submit.type = "submit";
      submit.textContent = cancel.label || "Cancel the gate";
      form.append(token, next, label, effect, submit);
      wrapper.appendChild(form);
    }
    const details = document.createElement("details");
    details.className = "card-json";
    const summary = document.createElement("summary");
    summary.textContent = "Technical details (JSON)";
    const raw = document.createElement("pre");
    raw.textContent = JSON.stringify(data.raw || data, null, 2);
    details.append(summary, raw);
    wrapper.appendChild(details);
    openDrawer(data.heading || "Can't move this item yet", wrapper);
  };

  const stopTail = () => {
    state.generation += 1;
    if (state.timer) clearTimeout(state.timer);
    state.timer = 0;
    if (state.ws) {
      try {
        state.ws.close();
      } catch {}
      state.ws = null;
    }
  };
  const closeDrawer = () => {
    state.closed = true;
    stopTail();
    drawer.classList.add("hidden");
    body.replaceChildren();
    if (returnFocus && returnFocus.focus) returnFocus.focus();
    returnFocus = null;
  };
  closeButton.addEventListener("click", closeDrawer);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !drawer.classList.contains("hidden")) closeDrawer();
  });

  const appendTail = (line) => {
    state.text += `${line}\n`;
    const lines = state.text.split("\n");
    if (lines.length > MAX_TAIL_LINES) state.text = lines.slice(lines.length - MAX_TAIL_LINES).join("\n");
    if (state.paused) {
      state.pending.push(line);
      if (state.pending.length > 500) state.pending.shift();
      return;
    }
    renderTail();
  };
  const renderTail = () => {
    const pre = body.querySelector("pre.tail");
    if (!pre) return;
    pre.textContent = state.text;
    if (state.follow) pre.scrollTop = pre.scrollHeight;
  };

  const pollRunLog = async (runId, follow) => {
    const generation = state.generation;
    const fmt = tailFormat(state.run);
    const query = new URLSearchParams();
    if (fmt === "progress") query.set("format", "progress");
    if (!state.first) query.set("offset", String(state.offset));
    try {
      const response = await fetch(`/api/runs/${encodeURIComponent(runId)}/log?${query.toString()}`, {
        headers: { Accept: "application/json" },
      });
      if (generation !== state.generation) return;
      if (!response.ok) {
        appendTail(`# log unavailable (HTTP ${response.status})`);
        return;
      }
      const data = await response.json();
      state.first = false;
      if (data.reset) {
        state.text = "";
        appendTail("# log reset");
      }
      state.offset = Number(data.next_offset || state.offset || 0);
      if (data.log) appendTail(String(data.log).replace(/\n$/, ""));
      const status = body.querySelector(".tail-status");
      if (status) status.textContent = data.run && data.run.finished_at ? "finished" : "running";
      if (follow && !(data.run && data.run.finished_at)) {
        state.timer = setTimeout(() => pollRunLog(runId, true), 1000);
      }
    } catch {
      if (generation === state.generation) state.timer = setTimeout(() => pollRunLog(runId, follow), 2000);
    }
  };

  const connectChannel = async (run, since = 0) => {
    const generation = state.generation;
    try {
      const response = await fetch("/api/logs/channels", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrf() },
        body: JSON.stringify({ run_id: run.id }),
      });
      if (generation !== state.generation) return;
      if (!response.ok) {
        appendTail("# log daemon offline — showing persisted log");
        state.first = true;
        state.offset = 0;
        pollRunLog(run.id, !run.finished_at);
        return;
      }
      const info = await response.json();
      const sep = String(info.ws_url).includes("?") ? "&" : "?";
      const url = `${info.ws_url}${since ? `${sep}since=${since}` : ""}`;
      const ws = new WebSocket(url, ["af.logs.v1", `key.${info.key}`]);
      state.ws = ws;
      ws.onmessage = (message) => {
        let frame;
        try {
          frame = JSON.parse(message.data);
        } catch {
          return;
        }
        if (frame.type === "line") {
          state.lastSeq = frame.seq;
          appendTail(`[${frame.src}] ${frame.line}`);
        } else if (frame.type === "warn") {
          appendTail(`# ${frame.code}: ${frame.detail}`);
        } else if (frame.type === "source") {
          appendTail(`# source → ${frame.to}`);
        } else if (frame.type === "gap") {
          appendTail(`# gap ${frame.from}..${frame.to}`);
        } else if (frame.type === "state" && frame.state === "fatal") {
          appendTail(`# FATAL [${frame.src}] ${frame.line}`);
        } else if (frame.type === "end") {
          if (state.endSeen) return;
          state.endSeen = true;
          appendTail(`# stream ended (${frame.state || "ended"})`);
          if (!state.fallbackDone) {
            state.fallbackDone = true;
            appendTail("# persisted log:");
            state.first = true;
            state.offset = 0;
            pollRunLog(run.id, false);
          }
        }
      };
      ws.onclose = () => {
        if (generation !== state.generation || state.closed) return;
        state.timer = setTimeout(() => connectChannel(run, state.lastSeq || 0), 1500);
      };
    } catch {
      appendTail("# log daemon offline — showing persisted log");
      pollRunLog(run.id, !run.finished_at);
    }
  };

  const startTail = (run) => {
    stopTail();
    state.run = run;
    state.text = "";
    state.pending = [];
    state.offset = 0;
    state.first = true;
    state.lastSeq = 0;
    state.fallbackDone = false;
    state.endSeen = false;
    state.closed = false;
    const pre = body.querySelector("pre.tail");
    if (pre) pre.textContent = "";
    if (!run) {
      appendTail("# no stage runs yet");
      return;
    }
    if (run.finished_at) {
      pollRunLog(run.id, false);
      return;
    }
    if (run.runner_kind === "ssh_exec") connectChannel(run);
    else pollRunLog(run.id, true);
  };

  const appendCard = (parent, card) => {
    if (!card || typeof card !== "object") return;
    const article = document.createElement("div");
    article.className = `card card-${card.class || "generic"}${card.tone ? ` tone-${card.tone}` : ""}`;
    const head = document.createElement("div");
    head.className = "card-head";
    const headingWrap = document.createElement("div");
    headingWrap.className = "card-heading";
    if (card.kicker) {
      const kicker = document.createElement("p");
      kicker.className = "card-kicker";
      kicker.textContent = String(card.kicker);
      headingWrap.appendChild(kicker);
    }
    const heading = document.createElement("h3");
    heading.className = "card-title";
    heading.textContent = String(card.title || "");
    headingWrap.appendChild(heading);
    head.appendChild(headingWrap);
    if (card.status_indicator) {
      const badge = document.createElement("span");
      badge.className = `badge ${card.status_class || ""}${card.tone ? ` tone-${card.tone}` : ""} status-indicator`;
      badge.textContent = String(card.status_indicator);
      head.appendChild(badge);
    }
    article.appendChild(head);
    if (card.ask) {
      const ask = document.createElement("p");
      ask.className = "card-ask";
      const label = document.createElement("span");
      label.className = "card-ask-label";
      label.textContent = "What this is asking: ";
      ask.append(label, document.createTextNode(String(card.ask)));
      article.appendChild(ask);
    }
    if (card.why) {
      const why = document.createElement("p");
      why.className = "card-why";
      why.textContent = String(card.why);
      article.appendChild(why);
    }
    if (card.purpose) {
      const purpose = document.createElement("p");
      purpose.className = "card-purpose";
      const label = document.createElement("strong");
      label.textContent = "What this is for: ";
      purpose.append(label, document.createTextNode(String(card.purpose)));
      article.appendChild(purpose);
    }
    if (card.state_sentence) {
      const state = document.createElement("p");
      state.className = "card-state";
      const label = document.createElement("strong");
      label.textContent = "Status: ";
      state.append(label, document.createTextNode(String(card.state_sentence)));
      article.appendChild(state);
    }
    const bars = [card.progress, card.effort].filter(
      (bar) => bar && typeof bar === "object",
    );
    if (bars.length) {
      const wrap = document.createElement("div");
      wrap.className = "card-progress";
      for (const bar of bars) {
        const row = document.createElement("div");
        row.className = "progress";
        const label = document.createElement("span");
        label.className = "progress-label";
        label.textContent = `${bar.label || ""} · ${bar.percent ?? 0}%`;
        const track = document.createElement("div");
        track.className = "progress-track";
        track.setAttribute("role", "progressbar");
        track.setAttribute("aria-label", String(bar.label || "progress"));
        track.setAttribute("aria-valuenow", String(bar.percent ?? 0));
        track.setAttribute("aria-valuemin", "0");
        track.setAttribute("aria-valuemax", "100");
        const fill = document.createElement("div");
        fill.className = `progress-fill${bar.tone ? ` tone-${bar.tone}` : ""}`;
        fill.style.width = `${Math.max(0, Math.min(100, Number(bar.percent) || 0))}%`;
        track.appendChild(fill);
        row.append(label, track);
        wrap.appendChild(row);
      }
      article.appendChild(wrap);
    }
    if (Array.isArray(card.fields) && card.fields.length) {
      const table = document.createElement("table");
      table.className = "card-fields";
      const tbody = document.createElement("tbody");
      for (const row of card.fields) {
        if (!row || typeof row !== "object") continue;
        const tr = document.createElement("tr");
        const th = document.createElement("th");
        th.setAttribute("scope", "row");
        th.textContent = String(row.label || "");
        const td = document.createElement("td");
        if (row.href) {
          const link = document.createElement("a");
          link.href = String(row.href);
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          link.textContent = String(row.value ?? row.href);
          td.appendChild(link);
        } else {
          td.textContent = String(row.value ?? "");
        }
        tr.append(th, td);
        tbody.appendChild(tr);
      }
      table.appendChild(tbody);
      article.appendChild(table);
    }
    for (const block of Array.isArray(card.summary) ? card.summary : []) {
      if (block && Array.isArray(block.bullets) && block.bullets.length) {
        const wrap = document.createElement("div");
        wrap.className = "card-summary";
        if (block.label) {
          const strong = document.createElement("strong");
          strong.textContent = `${block.label}: `;
          wrap.appendChild(strong);
        }
        const list = document.createElement("ul");
        for (const bullet of block.bullets) {
          const li = document.createElement("li");
          li.textContent = String(bullet);
          list.appendChild(li);
        }
        wrap.appendChild(list);
        article.appendChild(wrap);
        continue;
      }
      const paragraph = document.createElement("p");
      paragraph.className = "card-summary";
      if (block && block.label) {
        const strong = document.createElement("strong");
        strong.textContent = `${block.label}: `;
        paragraph.appendChild(strong);
      }
      paragraph.appendChild(document.createTextNode(String(block && block.text ? block.text : block || "")));
      article.appendChild(paragraph);
    }
    if (Array.isArray(card.evidence) && card.evidence.length) {
      const list = document.createElement("ul");
      list.className = "card-evidence";
      for (const item of card.evidence) {
        if (!item || typeof item !== "object") continue;
        const li = document.createElement("li");
        if (item.href) {
          const link = document.createElement("a");
          link.href = String(item.href);
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          link.textContent = String(item.label || item.href);
          li.appendChild(link);
        } else {
          li.textContent = String(item.label || "");
        }
        if (item.value && item.value !== item.label) li.appendChild(document.createTextNode(` — ${item.value}`));
        list.appendChild(li);
      }
      article.appendChild(list);
    } else if (card.evidence_note) {
      const note = document.createElement("p");
      note.className = "card-evidence-note";
      note.textContent = String(card.evidence_note);
      article.appendChild(note);
    }
    if (card.estimates && typeof card.estimates === "object") {
      const estimates = document.createElement("div");
      estimates.className = "card-estimates";
      for (const [key, value] of Object.entries(card.estimates)) {
        if (!value) continue;
        const line = document.createElement("span");
        line.textContent = key === "basis" ? `Basis: ${value}` : `${labelKey(key)}: ${value}`;
        estimates.appendChild(line);
      }
      article.appendChild(estimates);
    }
    for (const note of Array.isArray(card.notes) ? card.notes : []) {
      const paragraph = document.createElement("p");
      paragraph.className = "card-note";
      paragraph.textContent = String(note);
      article.appendChild(paragraph);
    }
    if (card.last_attempt) {
      const attempt = document.createElement("p");
      attempt.className = "card-note";
      attempt.textContent = String(card.last_attempt);
      article.appendChild(attempt);
    }
    parent.appendChild(article);
  };

  const renderDrawer = (data, preferredRunId = "") => {
    const item = data.item || {};
    state.item = item;
    const wrapper = document.createElement("div");
    if (data.card) {
      appendCard(wrapper, data.card);
    }
    for (const gateCard of Array.isArray(data.gate_cards) ? data.gate_cards : []) {
      appendCard(wrapper, gateCard);
    }
    const header = document.createElement("div");
    header.className = "drawer-summary";
    header.innerHTML = "";
    const lines = [
      `${humanLabel(item.track)} · ${humanLabel(item.stage)} · ${humanLabel(item.status)}`,
      `${item.target_lane || "no lane"} · tier ${item.priority_tier ?? "—"} · ${item.node_cost ?? "?"} node(s)`,
      item.last_error_sig ? `last error: ${item.last_error_sig}` : "",
    ].filter(Boolean);
    for (const line of lines) {
      const div = document.createElement("div");
      div.className = "meta";
      div.textContent = line;
      header.appendChild(div);
    }
    if (!data.card) {
      const modelRepo = String(item.model_repo || "");
      if (modelRepo) {
        const revision = item.model_revision
          ? ` @ ${String(item.model_revision).slice(0, 12)}`
          : "";
        const model = document.createElement("div");
        model.className = "meta";
        model.textContent = `model: ${modelRepo}${revision} · license ${item.license_status || "unknown"}`;
        header.appendChild(model);
        if (/^[A-Za-z0-9][A-Za-z0-9._-]*\/[A-Za-z0-9][A-Za-z0-9._-]*$/.test(modelRepo)) {
          const link = document.createElement("a");
          link.className = "btn-link";
          link.href = `https://huggingface.co/${modelRepo}`;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          link.textContent = "Model card";
          header.appendChild(link);
        }
      }
      wrapper.appendChild(header);
    }

    const runs = Array.isArray(data.stage_runs) ? data.stage_runs : [];
    const stageRuns = runs.filter((run) => run.run_kind !== "triage");
    const triageRuns = runs.filter((run) => run.run_kind === "triage");
    const list = document.createElement("div");
    list.className = "run-list";
    const addGroup = (label, group) => {
      if (!group.length) return;
      const heading = document.createElement("div");
      heading.className = "run-group";
      heading.textContent = label;
      list.appendChild(heading);
      for (const run of group) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "run-row";
        button.dataset.runId = run.id;
        button.textContent = `${run.run_kind === "triage" ? "triage" : `#${run.attempt}`} ${run.stage} · ${run.runner_kind} · ${run.status}${run.cost_usd ? ` · $${Number(run.cost_usd).toFixed(3)}` : ""}${run.error_class ? ` · ${run.error_class}` : ""}`;
        if (run.log_path) button.title = run.log_path;
        if (run.id === state.selectedRunId) button.classList.add("is-active");
        button.addEventListener("click", () => {
          state.selectedRunId = run.id;
          for (const other of list.querySelectorAll(".run-row")) other.classList.remove("is-active");
          button.classList.add("is-active");
          startTail(run);
        });
        list.appendChild(button);
      }
    };
    addGroup("Stage runs", stageRuns);
    addGroup("Troubleshooting turns", triageRuns);
    wrapper.appendChild(list);

    const controls = document.createElement("div");
    controls.className = "tail-controls";
    const pause = document.createElement("button");
    pause.type = "button";
    pause.textContent = "Pause";
    pause.setAttribute("aria-pressed", "false");
    pause.addEventListener("click", () => {
      state.paused = !state.paused;
      pause.textContent = state.paused ? "Resume" : "Pause";
      pause.setAttribute("aria-pressed", String(state.paused));
      if (!state.paused) {
        for (const line of state.pending) state.text += `${line}\n`;
        state.pending = [];
        renderTail();
      }
    });
    const status = document.createElement("span");
    status.className = "meta tail-status";
    status.textContent = "idle";
    controls.append(pause, status);
    wrapper.appendChild(controls);

    const pre = document.createElement("pre");
    pre.className = "tail discovery-log";
    pre.setAttribute("aria-live", "off");
    pre.addEventListener("scroll", () => {
      state.follow = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 24;
    });
    wrapper.appendChild(pre);

    const details = document.createElement("details");
    details.className = "card-json";
    const summary = document.createElement("summary");
    summary.textContent = "Technical details (JSON)";
    const raw = document.createElement("pre");
    raw.textContent = JSON.stringify(data, null, 2);
    details.append(summary, raw);
    wrapper.appendChild(details);

    const selected = preferredRunId
      ? runs.find((run) => run.id === preferredRunId)
      : runs.find((run) => run.id === state.selectedRunId) || pickCurrentRun(item, runs);
    state.selectedRunId = selected ? selected.id : "";
    if (selected) {
      for (const button of list.querySelectorAll(".run-row")) {
        button.classList.toggle("is-active", button.dataset.runId === selected.id);
      }
    }
    openDrawer(`${item.title || state.itemId} (${state.itemId})`, wrapper);
    startTail(selected);
  };

  const openItem = async (itemId, preferredRunId = "") => {
    state.itemId = String(itemId || "");
    state.closed = false;
    try {
      const response = await fetch(`/board/items/${encodeURIComponent(state.itemId)}/detail/`, {
        headers: { Accept: "application/json" },
      });
      if (!response.ok) return;
      renderDrawer(await response.json(), preferredRunId);
    } catch {
      /* the drawer stays as-is on a transient failure */
    }
  };
  window.factoryOpenItem = openItem;
  document.addEventListener("click", (event) => {
    const button = event.target.closest && event.target.closest("[data-inspect-item]");
    if (button) openItem(button.getAttribute("data-inspect-item"));
  });

  // Global SSE: badges + [data-live] refresh + feed fan-out.
  installLiveInputGuard();
  let timer = 0;
  const schedule = (event) => {
    let parsed = null;
    try {
      parsed = JSON.parse(event.data);
    } catch {
      parsed = null;
    }
    if (parsed && String(parsed.event_type || "").endsWith(".progress")) return;
    clearTimeout(timer);
    timer = setTimeout(() => {
      if (drawer.classList.contains("hidden")) refreshLive();
    }, 400);
  };
  const events = new EventSource("/board/events/");
  window.factoryEvents = events;
  events.onopen = () => {
    if (sseBadge) sseBadge.textContent = "SSE: live";
  };
  events.onerror = () => {
    if (sseBadge) sseBadge.textContent = "SSE: reconnecting";
  };
  events.onmessage = schedule;
}

// ---------------------------------------------------------------- activity
export function installActivityFeed() {
  const feed = document.getElementById("activity-feed");
  if (!feed) return;
  const entitySelect = document.getElementById("activity-entity");
  const eventInput = document.getElementById("activity-event");
  const searchInput = document.getElementById("activity-search");
  const pauseButton = document.getElementById("activity-pause");
  const status = document.getElementById("activity-status");
  const ring = [];
  let paused = false;
  let maxSeq = 0;

  const filters = () => ({
    entityType: entitySelect ? entitySelect.value : "",
    eventType: eventInput ? eventInput.value.trim() : "",
    search: searchInput ? searchInput.value.trim() : "",
  });

  const render = () => {
    const rows = ring.filter((event) => filterEvent(event, filters()));
    feed.replaceChildren();
    for (const event of rows) {
      const row = document.createElement("button");
      row.type = "button";
      row.className = "event-row";
      row.tabIndex = -1;
      row.dataset.seq = String(event.id || "");
      const target = entityTarget(event);
      if (!target) row.classList.add("is-passive");
      row.innerHTML = "";
      const time = document.createElement("span");
      time.className = "event-time";
      time.textContent = fmtTs(event.ts);
      const type = document.createElement("span");
      type.className = "event-type";
      type.textContent = event.event_type || "";
      const entity = document.createElement("span");
      entity.className = "event-entity";
      entity.textContent = `${event.entity_type || ""}:${event.entity_id || ""}`;
      const summary = document.createElement("span");
      summary.className = "event-summary";
      summary.textContent = summarizeEvent(event);
      row.append(time, type, entity, summary);
      if (target) {
        row.addEventListener("click", () => window.factoryOpenItem && window.factoryOpenItem(target.id, target.runId || ""));
        row.addEventListener("dblclick", (clickEvent) => clickEvent.preventDefault());
      }
      feed.appendChild(row);
    }
    if (rows.length) rows[rows.length - 1].tabIndex = 0;
    if (!paused) feed.scrollTop = feed.scrollHeight;
    if (status) status.textContent = `${rows.length}/${ring.length} events · SSE ${window.factoryEvents ? "live" : "off"}`;
  };

  const ingest = (event) => {
    if (!event || typeof event !== "object") return;
    if (typeof event.id === "number") {
      if (event.id <= maxSeq) return;
      maxSeq = event.id;
    }
    ring.push(event);
    boundedRows(ring, MAX_FEED_ROWS);
    while (ring.length > MAX_FEED_ROWS) ring.shift();
    if (!paused) render();
  };

  const seed = async () => {
    try {
      const response = await fetch("/api/events/recent?limit=200");
      if (!response.ok) return;
      const data = await response.json();
      for (const event of data.events || []) ingest(event);
      render();
    } catch {
      render();
    }
  };

  entitySelect && entitySelect.addEventListener("change", render);
  eventInput && eventInput.addEventListener("input", () => setTimeout(render, 250));
  searchInput && searchInput.addEventListener("input", () => setTimeout(render, 250));
  pauseButton &&
    pauseButton.addEventListener("click", () => {
      paused = !paused;
      pauseButton.textContent = paused ? "Resume" : "Pause";
      pauseButton.setAttribute("aria-pressed", String(paused));
      if (!paused) render();
    });
  document.addEventListener("keydown", (event) => {
    if (event.key === "/" && document.activeElement !== searchInput) {
      const tag = document.activeElement && document.activeElement.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA") return;
      event.preventDefault();
      searchInput && searchInput.focus();
    } else if (event.key === "Escape" && document.activeElement === searchInput) {
      searchInput.value = "";
      searchInput.blur();
      render();
    }
  });
  feed.addEventListener("keydown", (event) => {
    const rows = [...feed.querySelectorAll(".event-row")];
    if (!rows.length) return;
    const current = rows.indexOf(document.activeElement);
    let next = current;
    if (event.key === "ArrowDown") next = Math.min(rows.length - 1, current + 1);
    else if (event.key === "ArrowUp") next = Math.max(0, current - 1);
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = rows.length - 1;
    else if ((event.key === "Enter" || event.key === " ") && current >= 0) {
      event.preventDefault();
      rows[current].click();
      return;
    } else return;
    event.preventDefault();
    rows[current].tabIndex = -1;
    rows[next].tabIndex = 0;
    rows[next].focus();
  });

  if (window.factoryEvents) {
    window.factoryEvents.addEventListener("message", (event) => {
      try {
        ingest(JSON.parse(event.data));
      } catch {}
    });
  }
  seed();
}

// ---------------------------------------------------------------- PR refresh
export function installPrRefresh() {
  const box = document.getElementById("pr-refresh-status");
  if (!box) return;
  const button = document.getElementById("pr-refresh");
  const text = document.getElementById("pr-refresh-text");
  const counts = document.getElementById("pr-counts");
  const url = box.dataset.refreshUrl;
  if (!url) return;

  const ageText = (iso) => {
    const when = new Date(iso || "").getTime();
    if (!Number.isFinite(when)) return "just now";
    const minutes = Math.max(0, Math.round((Date.now() - when) / 60000));
    if (minutes < 1) return "just now";
    return `${minutes} minute${minutes === 1 ? "" : "s"} ago`;
  };

  const render = async () => {
    if (button) button.disabled = true;
    if (text) text.textContent = "Checking GitHub…";
    try {
      const response = await fetch(url, { headers: { Accept: "application/json" } });
      if (!response.ok) throw new Error(`refresh failed (${response.status})`);
      const data = await response.json();
      const rows = Array.isArray(data.rows) ? data.rows : [];
      const byUrl = new Map(rows.map((row) => [row.pr_url, row]));
      const errors = [];
      let open = 0;
      let merged = 0;
      for (const card of document.querySelectorAll("[data-pr-url]")) {
        const row = byUrl.get(card.dataset.prUrl);
        if (!row) continue;
        const badge = card.querySelector("[data-pr-state]");
        if (row.error) {
          errors.push(`${row.number ? `#${row.number}` : row.pr_url}: ${row.error}`);
          if (badge) {
            badge.textContent = "check failed";
            badge.className = "badge err status-indicator";
          }
          continue;
        }
        const state = String(row.state || "").toUpperCase();
        if (state === "OPEN") open += 1;
        else if (state === "MERGED") merged += 1;
        if (badge) {
          badge.textContent = state || "unknown";
          badge.className = `badge ${state === "MERGED" ? "ok" : state === "CLOSED" ? "err" : "warn"} status-indicator`;
        }
      }
      if (counts) {
        const branches = document.querySelectorAll("#branches-list .card-branch").length;
        counts.textContent = `${rows.length} pull request${rows.length === 1 ? "" : "s"} (${open} open, ${merged} merged), ${branches} branch${branches === 1 ? "" : "es"} awaiting a pull request`;
      }
      if (text) {
        text.classList.toggle("err", errors.length > 0);
        text.textContent = errors.length
          ? `checked ${ageText(data.checked_at)}; ${errors.length} pull request${errors.length === 1 ? "" : "s"} failed: ${errors[0]}`
          : `checked ${ageText(data.checked_at)}`;
      }
    } catch (err) {
      if (text) {
        text.textContent = `refresh failed: ${err && err.message ? err.message : err}`;
        text.classList.add("err");
      }
    } finally {
      if (button) button.disabled = false;
    }
  };

  if (button) button.addEventListener("click", render);
  render();
}

"""Node-gated checks for the live view's pure helpers (no DOM at import)."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


STATIC_DIR = Path(__file__).parents[1] / "autofactory" / "web" / "static"

NODE_TEST = r"""
import assert from "node:assert/strict";
const mod = await import("__MODULE_URL__");

const item = { id: "i1", status: "running", stage: "fit_assessment" };
const runs = [
  { id: "r1", status: "failed", stage: "fit_assessment", runner_kind: "omp", finished_at: "x", log_path: "/tmp/a.jsonl" },
  { id: "r2", status: "running", stage: "fit_assessment", runner_kind: "omp", finished_at: "" },
];
assert.equal(mod.pickCurrentRun(item, runs).id, "r2");
assert.equal(mod.pickCurrentRun({ ...item, status: "queued" }, runs).id, "r1");
assert.equal(
  mod.pickCurrentRun({ ...item, status: "queued" }, [runs[0]]).id,
  "r1"
);
assert.equal(mod.pickCurrentRun(item, []), null);

const supportItem = { id: "s1", status: "running", stage: "researching" };
const supportRun = {
  id: "sr1",
  status: "running",
  stage: "researching",
  runner_kind: "omp",
  finished_at: "",
  log_path: "/tmp/support.jsonl",
};
assert.equal(mod.pickCurrentRun(supportItem, [supportRun]).id, "sr1");
assert.equal(
  mod.summarizeEvent({
    id: 8,
    event_type: "stage_run.progress",
    entity_type: "stage_run",
    entity_id: "sr1",
    payload: { line: "tool: grep kernel", item_id: "s1", stage: "researching" },
  }),
  "tool: grep kernel"
);

assert.equal(mod.describePayload({ status: "running", cost_usd: 0.5 }), "Status: running · Cost usd: 0.5");
assert.equal(mod.describePayload({ nested: { a: 1, b: 2 } }), "Nested: A, B");
assert.equal(mod.describePayload(null), "");
assert.equal(
  mod.summarizeEvent({ event_type: "weird.event", payload: { foo: "bar" } }),
  "Foo: bar"
);

assert.equal(mod.tailFormat({ runner_kind: "omp" }), "progress");
assert.equal(mod.tailFormat({ runner_kind: "ssh_exec" }), "raw");

assert.deepEqual(mod.boundedRows([1, 2, 3], 2), [2, 3]);
assert.deepEqual(mod.boundedRows([1, 2], 5), [1, 2]);

const event = {
  id: 7,
  event_type: "stage_run.progress",
  entity_type: "stage_run",
  entity_id: "run-1",
  payload: { line: "tool: read a", item_id: "i1" },
};
assert.equal(mod.summarizeEvent(event), "tool: read a");
assert.deepEqual(mod.entityTarget(event), { kind: "item", id: "i1", runId: "run-1" });
assert.deepEqual(mod.entityTarget({ entity_type: "item", entity_id: "i2" }), { kind: "item", id: "i2" });
assert.equal(mod.entityTarget({ entity_type: "gate", entity_id: "g" }), null);
assert.equal(
  mod.summarizeEvent({
    event_type: "item.transitioned",
    payload: { from_stage: "a", from_status: "queued", to_stage: "b", to_status: "running" },
  }),
  "a/queued → b/running"
);

assert.equal(mod.filterEvent(event, { entityType: "stage_run" }), true);
assert.equal(mod.filterEvent(event, { entityType: "item" }), false);
assert.equal(mod.filterEvent(event, { eventType: "progress" }), true);
assert.equal(mod.filterEvent(event, { search: "TOOL" }), true);
assert.equal(mod.filterEvent(event, { search: "missing" }), false);

// installPrRefresh: refresh on load, merged badge, and an explicit failure.
const els = new Map();
const badge = { textContent: "", className: "" };
const prCard = {
  dataset: { prUrl: "https://github.com/example/repo/pull/4" },
  querySelector: () => badge,
};
const text = { textContent: "", classList: { toggle() {}, add() {}, remove() {} } };
const counts = { textContent: "" };
const button = {
  disabled: false,
  listeners: [],
  addEventListener(_name, fn) { this.listeners.push(fn); },
};
els.set("pr-refresh-status", { dataset: { refreshUrl: "http://board.test/board/receipts/refresh/" } });
els.set("pr-refresh", button);
els.set("pr-refresh-text", text);
els.set("pr-counts", counts);
globalThis.document = {
  getElementById: (id) => els.get(id) ?? null,
  querySelectorAll: (selector) => (selector === "[data-pr-url]" ? [prCard] : []),
};
let mode = "ok";
globalThis.fetch = async () => {
  if (mode === "error") throw new Error("gh auth expired");
  return {
    ok: true,
    json: async () => ({
      checked_at: new Date(Date.now() - 5 * 60000).toISOString(),
      rows: [{ pr_url: prCard.dataset.prUrl, number: 4, state: "MERGED" }],
    }),
  };
};
mod.installPrRefresh();
await new Promise((resolve) => setTimeout(resolve, 10));
assert.equal(badge.textContent, "MERGED");
assert.match(badge.className, /badge ok/);
assert.match(text.textContent, /^checked 5 minutes ago$/);
assert.equal(
  counts.textContent,
  "1 pull request (0 open, 1 merged), 0 branches awaiting a pull request"
);

mode = "error";
await button.listeners[0]();
assert.equal(text.textContent, "refresh failed: gh auth expired");
assert.equal(button.disabled, false);
"""


@unittest.skipUnless(shutil.which("node"), "node runtime required")
class LiveViewHelperTests(unittest.TestCase):
    def test_helpers(self) -> None:
        module_url = STATIC_DIR / "live-view.js"
        source = NODE_TEST.replace("__MODULE_URL__", module_url.as_uri())
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "test.mjs"
            script.write_text(source, encoding="utf-8")
            result = subprocess.run(
                ["node", str(script)], capture_output=True, text=True, timeout=30
            )
        self.assertEqual(result.returncode, 0, result.stderr)


LIVE_GUARD_HARNESS = r"""
import assert from "node:assert/strict";
const mod = await import("__MODULE_URL__");

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

function control(props = {}) {
  return {
    tagName: "INPUT",
    type: "text",
    value: "",
    checked: false,
    hasAttribute: () => false,
    ...props,
  };
}

function liveNode(id, children = []) {
  const node = {
    id,
    children,
    scrollTop: 0,
    scrollLeft: 0,
    replacedWith: null,
    querySelectorAll: (selector) => (selector === "*" ? children : []),
    replaceWith(next) {
      node.replacedWith = next;
    },
    contains: (el) => el === node || children.includes(el),
  };
  return node;
}

function wire({ controls = [], live = [], note = { hidden: true } } = {}) {
  const parsed = new Map();
  const calls = { fetch: 0 };
  const doc = {
    activeElement: null,
    body: {},
    controls,
    live,
    listeners: {},
    getElementById: (id) => (id === "live-paused-note" ? note : null),
    querySelectorAll: (selector) => (selector === "[data-live]" ? doc.live : doc.controls),
    addEventListener: (name, fn) => {
      (doc.listeners[name] ||= []).push(fn);
    },
  };
  globalThis.document = doc;
  globalThis.location = { pathname: "/board/fleet/", search: "" };
  globalThis.window = {
    scrollX: 0,
    scrollY: 0,
    scrolled: null,
    scrollTo(x, y) {
      this.scrolled = [x, y];
    },
  };
  globalThis.DOMParser = class {
    parseFromString() {
      return { getElementById: (id) => parsed.get(id) ?? null };
    }
  };
  globalThis.fetch = async () => {
    calls.fetch += 1;
    return { ok: false, text: async () => "" };
  };
  return { doc, parsed, note, calls };
}
"""


@unittest.skipUnless(shutil.which("node"), "node runtime required")
class LiveInputGuardTests(unittest.TestCase):
    """The live view must never replace a node holding unsaved operator input."""

    def run_node(self, body: str) -> None:
        module_url = STATIC_DIR / "live-view.js"
        source = (LIVE_GUARD_HARNESS + body).replace("__MODULE_URL__", module_url.as_uri())
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "test.mjs"
            script.write_text(source, encoding="utf-8")
            result = subprocess.run(
                ["node", str(script)], capture_output=True, text=True, timeout=30
            )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_has_unsaved_input_covers_every_editable_control(self) -> None:
        self.run_node(
            r"""
{
  const text = control();
  const area = control({ tagName: "TEXTAREA", type: "textarea" });
  const select = control({ tagName: "SELECT", type: "select-one", selectedOptions: [{ value: "a" }] });
  const box = control({ type: "checkbox", checked: false });
  const radio = control({ type: "radio", checked: true });
  const file = control({ type: "file" });
  const hidden = control({ type: "hidden", value: "token" });
  const submit = control({ type: "submit", value: "Save" });
  const region = control({
    tagName: "DIV",
    type: undefined,
    textContent: "draft",
    hasAttribute: (name) => name === "contenteditable",
  });
  const { doc } = wire({ controls: [text, area, select, box, radio, file, hidden, submit, region] });
  mod.captureInputBaseline(doc);
  assert.equal(mod.hasUnsavedInput(doc), false, "a freshly loaded page is clean");

  text.value = "typed";
  assert.equal(mod.hasUnsavedInput(doc), true, "a typed input is unsaved input");
  text.value = "";

  area.value = "a line";
  assert.equal(mod.hasUnsavedInput(doc), true, "a typed textarea is unsaved input");
  area.value = "";

  select.selectedOptions = [{ value: "b" }];
  assert.equal(mod.hasUnsavedInput(doc), true, "a changed select is unsaved input");
  select.selectedOptions = [{ value: "a" }];

  box.checked = true;
  assert.equal(mod.hasUnsavedInput(doc), true, "a ticked checkbox is unsaved input");
  box.checked = false;

  radio.checked = false;
  assert.equal(mod.hasUnsavedInput(doc), true, "an unticked radio is unsaved input");
  radio.checked = true;

  file.value = "C:\\fakepath\\weights.bin";
  assert.equal(mod.hasUnsavedInput(doc), true, "a chosen file is unsaved input");
  file.value = "";

  region.textContent = "draft plus a sentence";
  assert.equal(mod.hasUnsavedInput(doc), true, "an edited contenteditable region is unsaved input");
  region.textContent = "draft";

  hidden.value = "changed";
  submit.value = "changed";
  assert.equal(mod.hasUnsavedInput(doc), false, "hidden and submit controls are never unsaved input");
  assert.equal(mod.hasUnsavedInput(doc), false, "the page is clean again once every value is back");
}
"""
        )

    def test_dirty_input_blocks_the_swap_and_shows_the_pause_note(self) -> None:
        self.run_node(
            r"""
{
  const text = control();
  const live = liveNode("leases-list");
  const { note, calls } = wire({ controls: [text], live: [live] });
  mod.installLiveInputGuard();
  text.value = "half-typed reason";
  mod.refreshLive();
  await flush();
  assert.equal(calls.fetch, 0, "a dirty input must not trigger the page fetch");
  assert.equal(note.hidden, false, "the pause note is visible while input is unsaved");
  assert.equal(live.replacedWith, null, "no node is replaced while input is unsaved");
}
"""
        )

    def test_clean_page_swaps_and_hides_the_pause_note(self) -> None:
        self.run_node(
            r"""
{
  const text = control();
  const live = liveNode("leases-list");
  const { parsed, note } = wire({ controls: [text], live: [live] });
  mod.installLiveInputGuard();
  const next = liveNode("leases-list");
  parsed.set("leases-list", next);
  let fetches = 0;
  globalThis.fetch = async () => {
    fetches += 1;
    return { ok: true, json: async () => ({ fragments: { "leases-list": '<div id="leases-list" data-live></div>' } }) };
  };
  mod.refreshLive();
  await flush();
  assert.equal(fetches, 1, "a clean page re-fetches the current page");
  assert.equal(live.replacedWith, next, "a clean page swaps the live node");
  assert.equal(note.hidden, true, "the pause note stays hidden while updates flow");
}
"""
        )

    def test_dirty_textarea_and_select_block_the_swap(self) -> None:
        self.run_node(
            r"""
{
  const area = control({ tagName: "TEXTAREA", type: "textarea" });
  const select = control({ tagName: "SELECT", type: "select-one", selectedOptions: [{ value: "a" }] });
  const live = liveNode("leases-list");
  const { note, calls } = wire({ controls: [area, select], live: [live] });
  mod.installLiveInputGuard();

  area.value = "a line the operator typed";
  mod.refreshLive();
  await flush();
  assert.equal(calls.fetch, 0, "a dirty textarea must not trigger the page fetch");
  assert.equal(note.hidden, false);

  area.value = "";
  select.selectedOptions = [{ value: "b" }];
  mod.refreshLive();
  await flush();
  assert.equal(calls.fetch, 0, "a dirty select must not trigger the page fetch");
  assert.equal(note.hidden, false);
  assert.equal(live.replacedWith, null);
}
"""
        )

    def test_checked_fleet_fence_checkbox_blocks_the_swap(self) -> None:
        self.run_node(
            r"""
{
  const box = control({ type: "checkbox", checked: false });
  const live = liveNode("leases-list");
  const { doc, parsed, note } = wire({ controls: [box], live: [live] });
  mod.installLiveInputGuard();

  // The unfence confirmation box is unticked: not unsaved input, the card may refresh.
  const next = liveNode("leases-list");
  parsed.set("leases-list", next);
  globalThis.fetch = async () => ({ ok: true, json: async () => ({ fragments: { "leases-list": '<div id="leases-list" data-live></div>' } }) });
  mod.refreshLive();
  await flush();
  assert.equal(live.replacedWith, next, "an unticked checkbox does not hold the swap");

  // Tick it and the fleet card must stay put until the form is submitted.
  doc.live = [next];
  const after = liveNode("leases-list");
  parsed.set("leases-list", after);
  box.checked = true;
  let fetches = 0;
  globalThis.fetch = async () => {
    fetches += 1;
    return { ok: true, text: async () => "" };
  };
  mod.refreshLive();
  await flush();
  assert.equal(fetches, 0, "the fleet fence confirmation tick must block the swap");
  assert.equal(next.replacedWith, null);
  assert.equal(note.hidden, false);
}
"""
        )

    def test_focus_selection_and_scroll_survive_an_allowed_swap(self) -> None:
        self.run_node(
            r"""
{
  let focused = null;
  const input = {
    tagName: "INPUT",
    type: "text",
    value: "abcde",
    id: "",
    selectionStart: 3,
    selectionEnd: 5,
    hasAttribute: () => false,
    parentNode: null,
    closest: () => live,
    focus() {
      focused = this;
    },
    setSelectionRange(start, end) {
      this.range = [start, end];
    },
  };
  const form = { tagName: "FORM", children: [input], parentNode: null };
  input.parentNode = form;
  const live = liveNode("leases-list", [form]);
  form.parentNode = live;
  live.scrollTop = 40;
  const { doc, parsed } = wire({ controls: [input], live: [live] });
  doc.activeElement = input;
  mod.installLiveInputGuard();
  globalThis.window.scrollY = 300;

  const newInput = {
    tagName: "INPUT",
    type: "text",
    value: "abcde",
    id: "",
    hasAttribute: () => false,
    focus() {
      focused = this;
    },
    setSelectionRange(start, end) {
      this.range = [start, end];
    },
  };
  const newForm = { tagName: "FORM", children: [newInput], parentNode: null };
  newInput.parentNode = newForm;
  const newLive = liveNode("leases-list", [newForm]);
  newForm.parentNode = newLive;
  parsed.set("leases-list", newLive);
  globalThis.fetch = async () => ({ ok: true, json: async () => ({ fragments: { "leases-list": '<div id="leases-list" data-live></div>' } }) });

  mod.refreshLive();
  await flush();
  assert.equal(live.replacedWith, newLive);
  assert.equal(focused, newInput, "focus returns to the fresh copy of the control");
  assert.deepEqual(newInput.range, [3, 5], "caret and selection survive the swap");
  assert.equal(newLive.scrollTop, 40, "the swapped container keeps its scroll offset");
  assert.deepEqual(globalThis.window.scrolled, [0, 300], "the window keeps its scroll offset");
}
"""
        )

    def test_submit_clears_the_baseline_and_resumes_updates(self) -> None:
        self.run_node(
            r"""
{
  const text = control();
  const form = { querySelectorAll: () => [text] };
  const live = liveNode("leases-list");
  const { doc, parsed, note, calls } = wire({ controls: [text], live: [live] });
  mod.installLiveInputGuard();
  text.value = "typed then saved";
  mod.refreshLive();
  await flush();
  assert.equal(calls.fetch, 0);
  assert.equal(note.hidden, false);

  const submit = doc.listeners.submit[0];
  assert.ok(submit, "the guard listens for submit in the capture phase");
  submit({ target: form });
  assert.equal(note.hidden, true, "submitting clears the pause");

  const next = liveNode("leases-list");
  parsed.set("leases-list", next);
  globalThis.fetch = async () => ({ ok: true, json: async () => ({ fragments: { "leases-list": '<div id="leases-list" data-live></div>' } }) });
  mod.refreshLive();
  await flush();
  assert.equal(live.replacedWith, next, "live updates resume after a submit");
}
"""
        )


    def test_five_minute_sse_burst_stays_on_the_partial_endpoint(self) -> None:
        self.run_node(
            r"""
{
  const live = liveNode("leases-list");
  const { parsed } = wire({ controls: [], live: [live] });
  mod.installLiveInputGuard();
  const requested = [];
  globalThis.fetch = async (url) => {
    requested.push(url);
    parsed.set("leases-list", liveNode("leases-list"));
    return {
      ok: true,
      json: async () => ({ fragments: { "leases-list": '<div id="leases-list" data-live></div>' } }),
    };
  };
  // Five minutes at the 400 ms debounce: 750 SSE bursts.
  for (let i = 0; i < 750; i += 1) {
    mod.refreshLive();
    await flush();
  }
  assert.equal(requested.length, 750, "each burst asks for its fragments");
  const page = globalThis.location.pathname + globalThis.location.search;
  assert.equal(requested.includes(page), false, "no burst fetches the page HTML");
  for (const url of requested) {
    assert.ok(url.startsWith("/board/live/?url="), "every burst uses the live endpoint");
    assert.equal(decodeURIComponent(url.split("?url=")[1]), page);
  }
}
"""
        )


if __name__ == "__main__":
    unittest.main()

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


if __name__ == "__main__":
    unittest.main()

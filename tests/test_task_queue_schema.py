"""Guards for the closed register schema: one validator, one total repair, one audit.

The schema (`tools/task-queue.py`'s declared constants, projected to
`mad-science/queue.schema.json`) declares exactly one field set per state. This suite pins the
properties the owner directive asks for, not examples:

* `validate`/`audit`/`repair` are one engine (`defects`);
* `repair` is total over loadable rows: `validate(repair(x))` is clean;
* `repair` is idempotent and never touches a row that was already valid;
* `repair` never rewrites a `done` row's state, evidence or job id;
* every state × field mutation round-trips (the generator below);
* the arrow `queued -> authoring` exists and `scheduled/running -> authoring` stay refused.

Run: python3 -m unittest tests.test_task_queue_schema
"""

from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL = REPO_ROOT / "tools" / "task-queue.py"


def _load():
    spec = importlib.util.spec_from_file_location("task_queue", TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules["task_queue"] = module
    spec.loader.exec_module(module)
    return module


tq = _load()
RECIPE = "recipes/lane/arm.yaml"


def git_repo(root: Path) -> Path:
    path = root / RECIPE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("container: example/image:tag\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "--", RECIPE], check=True)
    return root


def base(tid: str, state: str) -> dict:
    row = {
        "id": tid, "title": tid, "estimate_h": 1.0, "state": state, "node_cost": "",
        "model": "", "notes": "n", "provenance": "p", "blocks": [], "blocked_by": [],
        "claimed_by": "", "claimed_at": "", "evidence": "", "artifact": "",
        "recipe": "", "tp": None, "env": {}, "scheduled_by": "", "scheduled_at": "",
        "window": "", "job_id": "",
    }
    # Drop the declared-absent keys: the writer emits only what it means.
    for key in ("artifact", "recipe", "tp", "env", "scheduled_by", "scheduled_at", "window",
                "job_id"):
        if row[key] in ("", None, {}):
            row.pop(key)
    if state == "backlogged":
        row["estimate_h"] = 0.0
    elif state in ("researching", "authoring"):
        row.update(claimed_by="owner", claimed_at="2026-12-03T00:00:00Z", notes="working")
    elif state == "queued":
        row.update(recipe=RECIPE, tp=1, node_cost="single", evidence="receipts/q.md")
    elif state == "scheduled":
        row.update(recipe=RECIPE, tp=1, node_cost="single", evidence="receipts/q.md",
                   scheduled_by="dispatcher", scheduled_at="2026-12-03T00:00:00Z", window="w1")
    elif state == "running":
        row.update(recipe=RECIPE, tp=1, node_cost="single", evidence="receipts/r.md",
                   claimed_by="worker", claimed_at="2026-12-03T00:00:00Z", job_id="job-1")
    elif state == "ask":
        row["title"] = f"{tid}: a question?"
    elif state == "done":
        row["evidence"] = "receipts/done.md"
    return row


def register(rows: list[dict], aux: list[dict] | None = None) -> dict:
    tasks = copy.deepcopy(rows) + copy.deepcopy(aux or [])
    mirror: dict[str, set] = {}
    for task in tasks:
        for target in task.get("blocks") or []:
            mirror.setdefault(target, set()).add(task["id"])
    for task in tasks:
        task["blocked_by"] = sorted(mirror.get(task["id"], set()))
    return {"priority_models": ["x"], "tasks": tasks}


class SchemaDocument(unittest.TestCase):
    def test_states_and_transitions_are_declared_once(self):
        doc = tq.schema_document()
        self.assertEqual(doc["states"], list(tq.STATES))
        self.assertEqual(doc["terminal"], ["done"])
        for state in tq.STATES:
            entry = doc["state_schema"][state]
            self.assertEqual(entry["requires"], sorted(tq.required_for(state)))
            self.assertEqual(set(entry["permits"]),
                             set(tq.allowed_for(state)))
            self.assertEqual(set(entry["requires"]) - set(entry["permits"]), set())

    def test_the_committed_projection_matches_and_a_stale_one_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "mad-science" / "queue.json"
            queue.parent.mkdir()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(tq.main(["--file", str(queue), "schema", "--write"]), 0)
            schema = queue.parent / "queue.schema.json"
            self.assertEqual(json.loads(schema.read_text()), tq.schema_document())
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(tq.main(["--file", str(queue), "schema", "--check"]), 0)
            schema.write_text("{}\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(tq.main(["--file", str(queue), "schema", "--check"]), 1)


class Invariants(unittest.TestCase):
    """One positive and one negative control per predicate, through the one engine."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = git_repo(Path(self.tmp.name))
        self.queue = self.root / "mad-science" / "queue.json"
        self.queue.parent.mkdir()

    def defects(self, rows, aux=None):
        return tq.defects(register(rows, aux), self.queue)

    def test_queued_requires_a_bootable_recipe(self):
        self.assertEqual(self.defects([base("a", "queued")]), [])
        row = base("a", "queued")
        row.pop("recipe")
        row.pop("tp")
        found = self.defects([row])
        self.assertTrue(any("queued requires a bootable recipe" in reason for _l, reason in found))

    def test_queued_requires_its_validation_receipt(self):
        row = base("a", "queued")
        row["evidence"] = ""
        self.assertTrue(any("validation receipt" in reason
                            for _l, reason in self.defects([row])))

    def test_authoring_may_carry_the_recipe_it_is_preparing(self):
        # A shared register is read from clones at different HEADs; the state, not the reader's
        # index, is the hold. A recipe on a preparation row is provenance and is never booted
        # (`queue_entries` excludes the state), so it is not a defect (2026-12-03).
        self.assertEqual(self.defects([base("a", "authoring")]), [])
        row = base("a", "authoring")
        row.update(recipe=RECIPE, tp=1, node_cost="single")
        self.assertEqual(self.defects([row]), [])

    def test_a_claim_lives_only_on_its_states(self):
        row = base("a", "queued")
        row.update(claimed_by="x", claimed_at="2026-12-03T00:00:00Z")
        self.assertTrue(any("a claim exists only on" in reason
                            for _l, reason in self.defects([row])))

    def test_a_window_lives_only_on_scheduled(self):
        row = base("a", "queued")
        row.update(window="w1", scheduled_by="d", scheduled_at="2026-12-03T00:00:00Z")
        self.assertTrue(any("scheduled_by/scheduled_at exist only" in reason
                            for _l, reason in self.defects([row])))

    def test_a_job_lives_only_on_running_and_done(self):
        row = base("a", "queued")
        row["job_id"] = "job-1"
        self.assertTrue(any("'job_id' exists only" in reason
                            for _l, reason in self.defects([row])))

    def test_blocked_names_a_blocker_and_ask_is_a_root(self):
        held = base("a", "blocked")
        held["blocked_by"] = []
        self.assertTrue(any("must name what blocks it" in reason
                            for _l, reason in self.defects([held])))
        ask = base("g", "ask")
        holder = base("a", "authoring")
        holder["blocks"] = ["g"]
        self.assertTrue(any("`ask` row is a root" in reason
                            for _l, reason in self.defects([holder, ask])))

    def test_unknown_and_forbidden_fields_are_errors(self):
        row = base("a", "authoring")
        row["bogus"] = 1
        self.assertTrue(any("unknown field" in reason for _l, reason in self.defects([row])))
        row = base("a", "backlogged")
        row.update(recipe=RECIPE, tp=1, node_cost="single")
        self.assertTrue(any("backlogged row is unowned" in reason
                            for _l, reason in self.defects([row])))

    def test_done_is_exempt_from_the_evidence_rule(self):
        row = base("a", "done")
        row["evidence"] = ""
        self.assertEqual(self.defects([row]), [])

    def test_every_state_has_a_valid_fixture(self):
        for state in tq.STATES:
            with self.subTest(state=state):
                aux = [base("gate", "ask")] if state == "blocked" else None
                rows = [base("a", state)]
                if state == "blocked":
                    aux[0]["blocks"] = ["a"]
                self.assertEqual(self.defects(rows, aux), [])


class Arrow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = git_repo(Path(self.tmp.name))
        self.queue = self.root / "mad-science" / "queue.json"
        self.queue.parent.mkdir()

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tq.main(["--file", str(self.queue), *argv])
        return code, out.getvalue() + err.getvalue()

    def test_backlogged_promotes_straight_to_authoring(self):
        self.queue.write_text(json.dumps(register([base("a", "backlogged")])), encoding="utf-8")
        code, text = self.cli("update", "--id", "a", "--state", "authoring",
                              "--claimed-by", "supply-watch", "--estimate-h", "2")
        self.assertEqual(code, 0, text)
        self.assertEqual(json.loads(self.queue.read_text())["tasks"][0]["state"], "authoring")

    def test_queued_returns_to_authoring_and_later_states_do_not(self):
        row = base("a", "queued")
        row.pop("recipe")
        row.pop("tp")
        self.queue.write_text(json.dumps(register([row])), encoding="utf-8")
        self.assertEqual(self.cli("update", "--id", "a", "--state", "authoring",
                                  "--claimed-by", "repair")[0], 0)
        self.queue.write_text(json.dumps(register([base("a", "scheduled")])), encoding="utf-8")
        code, text = self.cli("update", "--id", "a", "--state", "authoring",
                              "--claimed-by", "repair")
        self.assertEqual(code, 1)
        self.assertIn("not a legal transition", text)


class RepairProperty(unittest.TestCase):
    """The generator: every state × optional field mutation repairs to a valid register."""

    FIELDS = ("claimed_by", "claimed_at", "evidence", "artifact", "recipe", "tp", "env",
              "scheduled_by", "scheduled_at", "window", "job_id", "memory_risky",
              "exclude_hosts", "summary", "summary_src", "summary_at")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = git_repo(Path(self.tmp.name))
        self.queue = self.root / "mad-science" / "queue.json"
        self.queue.parent.mkdir()

    def aux(self, state):
        if state != "blocked":
            return None
        gate = base("gate", "ask")
        gate["blocks"] = ["a"]
        return [gate]

    def mutations(self, row, field):
        yield "remove", {k: v for k, v in row.items() if k != field}
        wrong = copy.deepcopy(row)
        wrong[field] = 123 if field not in ("env", "tp", "memory_risky") else "wrong"
        yield "wrong", wrong
        empty = copy.deepcopy(row)
        empty[field] = "" if field not in ("env",) else {}
        yield "empty", empty

    def test_repair_is_total_idempotent_and_preserves_valid_rows(self):
        cases = 0
        for state in tq.STATES:
            for field in self.FIELDS:
                for label, row in self.mutations(base("a", state), field):
                    with self.subTest(state=state, field=field, mutation=label):
                        cases += 1
                        data = register([row], self.aux(state))
                        repaired, _moves = tq.repair_plan(data, self.queue)
                        payload = {"priority_models": ["x"], "tasks": repaired}
                        self.assertEqual(tq.defects(payload, self.queue), [],
                                         f"{state}/{field}/{label} repaired to a red register")
                        again, moves = tq.repair_plan(payload, self.queue)
                        self.assertEqual(moves, [], "repair is not idempotent")
                        self.assertEqual(again, repaired)
        # Unknown field and dangling edge are part of the same property.
        for mutation in ("unknown", "dangling", "mirror"):
            cases += 1
            data = register([base("a", "authoring")])
            if mutation == "unknown":
                data["tasks"][0]["bogus"] = 1
            elif mutation == "dangling":
                data["tasks"][0]["blocks"] = ["ghost"]
            else:
                data["tasks"][0]["blocked_by"] = ["ghost"]
            repaired, _ = tq.repair_plan(data, self.queue)
            self.assertEqual(tq.defects({"priority_models": ["x"], "tasks": repaired},
                                        self.queue), [])
        self.assertGreaterEqual(cases, 400, f"only {cases} generated cases")

    def test_repair_never_touches_a_valid_row(self):
        for state in tq.STATES:
            with self.subTest(state=state):
                data = register([base("a", state)], self.aux(state))
                before = copy.deepcopy(data["tasks"])
                repaired, moves = tq.repair_plan(data, self.queue)
                self.assertEqual(moves, [], f"a valid {state} row was touched")
                self.assertEqual(repaired, before)

    def test_repair_never_rewrites_a_done_row(self):
        row = base("a", "done")
        row["evidence"] = ""          # exempt, must stay empty
        row["job_id"] = "job-9"       # history, must stay
        row["bogus"] = 1              # junk, may be stripped
        data = register([row])
        repaired, _ = tq.repair_plan(data, self.queue)
        done = repaired[0]
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["evidence"], "")
        self.assertEqual(done["job_id"], "job-9")
        self.assertNotIn("bogus", done)

    def test_a_row_with_no_provable_state_is_blocked_behind_a_repair_ask(self):
        row = base("a", "researching")
        row.update(estimate_h=0.0, notes="")
        row.pop("claimed_by")
        row.pop("claimed_at")
        data = register([row])
        repaired, _ = tq.repair_plan(data, self.queue)
        by_id = {t["id"]: t for t in repaired}
        self.assertEqual(by_id["a"]["state"], "blocked")
        ask = by_id["repair-a"]
        self.assertEqual(ask["state"], "ask")
        self.assertIn("repair-a", by_id["a"]["blocked_by"])
        self.assertTrue(ask["notes"].startswith("repair:"))
        _, moves = tq.repair_plan({"priority_models": ["x"], "tasks": repaired}, self.queue)
        self.assertEqual(moves, [], "a repair hold is not idempotent")


class RepairCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = git_repo(Path(self.tmp.name))
        self.queue = self.root / "mad-science" / "queue.json"
        self.queue.parent.mkdir()

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tq.main(["--file", str(self.queue), *argv])
        return code, out.getvalue() + err.getvalue()

    def seed(self):
        row = base("a", "queued")
        row.pop("recipe")
        row.pop("tp")
        self.queue.write_text(json.dumps(register([row])), encoding="utf-8")

    def test_audit_reports_and_repair_applies_once(self):
        self.seed()
        before = self.queue.read_bytes()
        code, text = self.cli("audit")
        self.assertEqual(code, 1)
        self.assertIn("queued requires a bootable recipe", text)
        self.assertEqual(self.cli("repair")[0], 0)
        self.assertEqual(self.queue.read_bytes(), before, "the dry run wrote")
        self.assertEqual(self.cli("repair", "--apply")[0], 0)
        row = json.loads(self.queue.read_text())["tasks"][0]
        self.assertEqual(row["state"], "authoring")
        self.assertEqual(row["claimed_by"], "repair")
        self.assertEqual(self.cli("audit")[0], 0)
        applied = self.queue.read_bytes()
        self.assertEqual(self.cli("repair", "--apply")[0], 0)
        self.assertEqual(self.queue.read_bytes(), applied, "the second apply wrote")
